import logging
import tempfile
import unittest
from pathlib import Path

from v2.brokers.mt5.session import ConnectionPolicy, Mt5Session
from v2.core.engine import Engine
from v2.core.events import EventBus
from v2.core.models import Candle, OrderKind, OrderRequest, OrderResult, Side, TradingParams
from v2.storage import SqliteStorage
from v2.storage.snapshots import SnapshotStore
from v2.tests.fake_mt5 import FakeMt5
from v2.tests.fakes import FakeBroker, FakeSession, make_account, make_signal

POLICY = ConnectionPolicy(timeout_ms=30000, retries=1, retry_delay_s=0.0, cleanup_pause_s=0.0, link_wait_s=0.0)


def candles(n=16, start=1794700000):
    return [Candle(start + 300 * i, 2000 + i, 2002 + i, 1999 + i, 2001 + i, 10 + i) for i in range(n)]


def snapshot_args(**over):
    base = dict(signal_id="telegram:-1:5", login=111, symbol="XAUUSD", side="BUY", tickets=[1, 2], entry_price=2000.0,
                stop_loss=1990.0, take_profits=[2010.0, 2020.0], lots=0.3, candles=candles())
    base.update(over)
    return base


class EquityHistoryTests(unittest.TestCase):
    def setUp(self):
        self.storage = SqliteStorage()
        self.addCleanup(self.storage.close)

    def test_points_come_back_in_chronological_order_per_account(self):
        risk = self.storage.risk
        for ts, equity in ((30.0, 103.0), (10.0, 101.0), (20.0, 102.0)):
            risk.record_equity(1, ts, equity, 100.0)
        risk.record_equity(2, 15.0, 999.0, 900.0)
        self.assertEqual(risk.equity_history(1), [(10.0, 101.0, 100.0), (20.0, 102.0, 100.0), (30.0, 103.0, 100.0)])
        self.assertEqual(risk.equity_history(2), [(15.0, 999.0, 900.0)])
        self.assertEqual(risk.equity_history(3), [])

    def test_limit_keeps_the_latest_points(self):
        for i in range(10):
            self.storage.risk.record_equity(1, float(i), 100.0 + i, 100.0)
        self.assertEqual([p[0] for p in self.storage.risk.equity_history(1, limit=3)], [7.0, 8.0, 9.0])


class AuditQueriesTests(unittest.TestCase):
    def setUp(self):
        self.storage = SqliteStorage()
        self.addCleanup(self.storage.close)

    def order(self, signal_id, login, label="TP1"):
        request = OrderRequest("XAUUSD", Side.BUY, OrderKind.MARKET, 0.1, 2000.0, 1990.0, 2010.0, 20, 1)
        self.storage.orders.record(signal_id, login, label, request, OrderResult(True, login * 10, 2000.1, 10009))

    def test_recent_orders_are_newest_first_and_filterable_by_account(self):
        self.order("a", 1)
        self.order("b", 2)
        self.order("c", 1, "TP2")
        self.assertEqual([o["signal_id"] for o in self.storage.orders.recent()], ["c", "b", "a"])
        self.assertEqual([o["signal_id"] for o in self.storage.orders.recent(login=1)], ["c", "a"])
        self.assertEqual(len(self.storage.orders.recent(limit=2)), 2)
        self.assertEqual(self.storage.orders.recent(login=99), [])

    def test_recent_signals_are_newest_first_with_status_and_text(self):
        self.storage.signals.register("s1", "telegram", 1, "BUY GOLD", 100.0)
        self.storage.signals.register("s2", "telegram", 2, "SELL GOLD", 200.0)
        self.storage.signals.set_status("s2", "executed", "2 compte(s)")
        rows = self.storage.signals.recent()
        self.assertEqual([r["signal_id"] for r in rows], ["s2", "s1"])
        self.assertEqual((rows[0]["status"], rows[0]["detail"], rows[0]["raw_text"]), ("executed", "2 compte(s)", "SELL GOLD"))
        self.assertEqual(len(self.storage.signals.recent(limit=1)), 1)


class SnapshotStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "snaps"

    def test_save_then_load_round_trips_the_trade_and_candles(self):
        store = SnapshotStore(self.dir)
        path = store.save(**snapshot_args(), ts=1794700000.0)
        data = SnapshotStore.load(path)
        self.assertEqual((data["symbol"], data["action"], data["timeframe"], data["tickets"], data["lots"]),
                         ("XAUUSD", "BUY", "M5", [1, 2], 0.3))
        self.assertEqual(len(data["candles"]), 16)
        self.assertEqual(data["candles"][0]["open"], 2000)
        self.assertEqual(data["take_profits"], [2010.0, 2020.0])

    def test_listing_is_newest_first_with_a_readable_label(self):
        store = SnapshotStore(self.dir)
        store.save(**snapshot_args(signal_id="old"), ts=1794700000.0)
        store.save(**snapshot_args(signal_id="new"), ts=1794703600.0)
        infos = store.list()
        self.assertEqual(len(infos), 2)
        self.assertIn("new", infos[0].path.name)
        self.assertRegex(infos[0].label, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}  XAUUSD  #111$")

    def test_only_the_latest_files_are_kept(self):
        store = SnapshotStore(self.dir, max_files=3)
        for i in range(6):
            store.save(**snapshot_args(signal_id=f"s{i}"), ts=1794700000.0 + i * 60)
        names = [info.path.name for info in store.list()]
        self.assertEqual(len(names), 3)
        self.assertTrue(all(any(f"s{i}" in n for n in names) for i in (3, 4, 5)))

    def test_unsafe_characters_never_reach_the_file_name(self):
        path = SnapshotStore(self.dir).save(**snapshot_args(signal_id="telegram:-100/12\\5", symbol="XAU/USD"), ts=1794700000.0)
        self.assertRegex(path.name, r"^[A-Za-z0-9._-]+$")

    def test_disabled_store_and_empty_candles_write_nothing(self):
        self.assertIsNone(SnapshotStore(None).save(**snapshot_args()))
        self.assertEqual(SnapshotStore(None).list(), [])
        self.assertIsNone(SnapshotStore(self.dir).save(**snapshot_args(candles=[])))
        self.assertFalse(self.dir.exists())

    def test_no_temporary_file_is_left_behind(self):
        SnapshotStore(self.dir).save(**snapshot_args())
        self.assertEqual([p.suffix for p in self.dir.iterdir()], [".json"])

    def test_unwritable_directory_is_reported_as_none(self):
        blocker = Path(self.tmp.name) / "file"
        blocker.write_text("x")
        with self.assertLogs("v2.storage.snapshots", level=logging.ERROR):
            self.assertIsNone(SnapshotStore(blocker / "sub").save(**snapshot_args()))


class CandleFakeSession(FakeSession):
    def candles(self, symbol, count=16):
        return candles(count)


class EngineSnapshotHookTests(unittest.TestCase):
    def build(self, session_cls=CandleFakeSession):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = SqliteStorage(snapshots_dir=Path(self.tmp.name))
        self.addCleanup(self.storage.close)
        self.account = make_account(1, live=False)
        self.broker = FakeBroker([session_cls(self.account)])
        self.engine = Engine(self.broker, self.storage, EventBus(), TradingParams(sniper_wait_s=0.0), clock=lambda: 1794700000.0)

    def test_an_executed_trade_saves_a_snapshot_and_an_equity_point(self):
        self.build()
        self.assertTrue(self.engine.handle_signal(make_signal(), [self.account]))
        infos = self.storage.snapshots.list()
        self.assertEqual(len(infos), 1)
        data = self.storage.snapshots.load(infos[0].path)
        self.assertEqual((data["login"], data["symbol"], data["action"], len(data["candles"])), (1, "XAUUSD", "BUY", 16))
        self.assertEqual(self.storage.risk.equity_history(1), [(1794700000.0, 10000.0, 10000.0)])

    def test_no_candles_means_no_snapshot_but_the_trade_still_goes_through(self):
        self.build(FakeSession)
        self.assertTrue(self.engine.handle_signal(make_signal(), [self.account]))
        self.assertEqual(self.storage.snapshots.list(), [])
        self.assertEqual(len(self.storage.orders.for_signal("s1")), 2)

    def test_a_snapshot_failure_never_breaks_the_signal_processing(self):
        self.build()

        def boom(**_kw):
            raise OSError("disque plein")

        self.storage.snapshots.save = boom
        with self.assertLogs("v2.core.engine", level=logging.ERROR):
            self.assertTrue(self.engine.handle_signal(make_signal(), [self.account]))
        self.assertEqual(len(self.storage.orders.for_signal("s1")), 2)
        self.assertEqual(len(self.storage.trades.list_open()), 1)


class SessionCandlesTests(unittest.TestCase):
    def open(self, mt5):
        return Mt5Session.open(mt5, make_account(123), r"C:\inst\123\terminal64.exe", POLICY, sleep=lambda _s: None)

    def test_m5_candles_are_mapped_in_chronological_order(self):
        mt5 = FakeMt5()
        with self.open(mt5) as session:
            result = session.candles("XAUUSD", 16)
        self.assertEqual(len(result), 16)
        self.assertTrue(all(isinstance(c, Candle) for c in result))
        self.assertEqual([c.time for c in result], sorted(c.time for c in result))
        self.assertEqual(result[1].time - result[0].time, 300)  # M5

    def test_unknown_symbol_has_no_candles(self):
        with self.open(FakeMt5()) as session:
            self.assertIsNone(session.candles("NOPE"))


if __name__ == "__main__":
    unittest.main()
