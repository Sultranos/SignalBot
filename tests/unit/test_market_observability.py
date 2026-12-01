import asyncio
import io
import json
import logging
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import URLError

from v2.core import events as ev
from v2.core.events import EventBus
from v2.market import yahoo
from v2.market.yahoo import MarketSnapshot, YahooMarketFeed, fetch_snapshot, parse_chart
from v2.observability.logging import (
    AuditLog, EventAuditor, EventLogger, SecretFilter, audit_record, setup_logging, teardown_logging,
)


def chart(price=2345.67, highs=(2300, None, 2400), lows=(2200, None, 2250)):
    return {"chart": {"result": [{"meta": {"regularMarketPrice": price},
                                  "indicators": {"quote": [{"high": list(highs), "low": list(lows)}]}}]}}


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class ParseChartTests(unittest.TestCase):
    def test_price_and_week_extremes(self):
        snapshot = parse_chart(chart())
        self.assertEqual((snapshot.online, snapshot.price, snapshot.week_high, snapshot.week_low), (True, 2345.67, 2400.0, 2200.0))

    def test_unusable_payloads_raise_value_error(self):
        for payload in ({}, {"chart": {"result": []}}, chart(price=None), chart(price=-1), chart(highs=(None,)),
                        chart(lows=()), chart(highs=(float("nan"),))):
            with self.assertRaises(ValueError, msg=payload):
                parse_chart(payload)


class FetchSnapshotTests(unittest.TestCase):
    def test_request_uses_the_gc_f_url_and_a_four_second_timeout(self):
        seen = {}

        def opener(request, timeout):
            seen.update(url=request.full_url, timeout=timeout)
            return FakeResponse(json.dumps(chart()).encode())

        snapshot = fetch_snapshot(opener=opener)
        self.assertTrue(snapshot.online)
        self.assertEqual(seen, {"url": "https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval=1d&range=7d", "timeout": 4.0})

    def test_network_and_data_errors_give_an_offline_snapshot_never_an_exception(self):
        def failing(request, timeout):
            raise URLError("offline")

        self.assertFalse(fetch_snapshot(opener=failing).online)
        self.assertIn("offline", fetch_snapshot(opener=failing).error)
        self.assertFalse(fetch_snapshot(opener=lambda r, timeout: FakeResponse(b"not json")).online)
        self.assertFalse(fetch_snapshot(opener=lambda r, timeout: FakeResponse(b"{}")).online)

    def test_module_does_not_import_metatrader(self):
        self.assertNotIn("MetaTrader5", vars(yahoo))


class FeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_publishes_every_interval_and_stops_on_event(self):
        bus = EventBus()
        queue, _ = bus.queue(ev.MarketUpdated)
        calls = []

        def fetch():
            calls.append(threading.current_thread().name)
            return MarketSnapshot(True, 2345.0 + len(calls), 2400.0, 2200.0)

        stop = asyncio.Event()
        task = asyncio.create_task(YahooMarketFeed(bus, interval_s=0.02, fetch=fetch).run(stop))
        await asyncio.sleep(0.2)
        stop.set()
        await asyncio.wait_for(task, 2)
        self.assertGreaterEqual(queue.qsize(), 3)
        first = queue.get_nowait()
        self.assertEqual((first.symbol, first.online, first.price, first.week_high, first.week_low, first.source),
                         ("XAUUSD", True, 2346.0, 2400.0, 2200.0, "Yahoo GC=F"))
        self.assertNotIn("MainThread", calls)  # la requête bloquante ne tourne jamais dans la boucle asyncio

    async def test_default_interval_is_ten_seconds(self):
        self.assertEqual(yahoo.INTERVAL_S, 10.0)
        self.assertEqual(YahooMarketFeed(EventBus())._interval_s, 10.0)

    async def test_failures_are_published_as_offline_without_stopping_the_feed(self):
        bus = EventBus()
        queue, _ = bus.queue()
        state = {"n": 0}

        def fetch():
            state["n"] += 1
            if state["n"] == 1:
                raise RuntimeError("boom")
            return MarketSnapshot(error="timeout") if state["n"] == 2 else MarketSnapshot(True, 1.0, 2.0, 0.5)

        stop = asyncio.Event()
        with self.assertLogs("v2.market.yahoo", level=logging.INFO):
            task = asyncio.create_task(YahooMarketFeed(bus, interval_s=0.01, fetch=fetch).run(stop))
            await asyncio.sleep(0.15)
            stop.set()
            await asyncio.wait_for(task, 2)
        online = [queue.get_nowait().online for _ in range(queue.qsize())]
        self.assertEqual(online[:3], [False, False, True])

    async def test_state_changes_are_logged_once_not_every_cycle(self):
        bus = EventBus()
        stop = asyncio.Event()
        feed = YahooMarketFeed(bus, interval_s=0.01, fetch=lambda: MarketSnapshot(error="down"))
        with self.assertLogs("v2.market.yahoo", level=logging.WARNING) as logs:
            task = asyncio.create_task(feed.run(stop))
            await asyncio.sleep(0.12)
            stop.set()
            await asyncio.wait_for(task, 2)
        self.assertEqual(len(logs.output), 1)


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "logs" / "orders_audit.jsonl"
        self.audit = AuditLog(self.path)
        self.addCleanup(self.audit.close)

    def lines(self):
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines()]

    def test_order_events_are_audited_with_all_required_fields(self):
        bus = EventBus()
        auditor = EventAuditor(bus, self.audit)
        self.addCleanup(auditor.close)
        bus.publish(ev.OrderResultEvent(signal_id="telegram:-1:5", login=100000001, account="step 1", label="TP1", ok=True,
                                        ticket=777, lots=0.21, price=2000.5, retcode=10009, message="done"))
        bus.publish(ev.OrderResultEvent(signal_id="telegram:-1:5", login=100000001, account="step 1", label="TP2", ok=False,
                                        lots=0.09, price=2000.5, retcode=10019, message="No money"))
        first, second = self.lines()
        self.assertEqual({k: first[k] for k in ("event", "signal_id", "login", "account", "label", "ok", "ticket", "volume", "price", "retcode")},
                         {"event": "order", "signal_id": "telegram:-1:5", "login": 100000001, "account": "step 1", "label": "TP1",
                          "ok": True, "ticket": 777, "volume": 0.21, "price": 2000.5, "retcode": 10009})
        self.assertEqual((second["ok"], second["retcode"], second["ticket"]), (False, 10019, 0))
        self.assertTrue(first["ts"].endswith("+00:00"))

    def test_other_lifecycle_events_are_audited_and_market_data_is_not(self):
        bus = EventBus()
        auditor = EventAuditor(bus, self.audit)
        self.addCleanup(auditor.close)
        bus.publish(ev.SignalReceived(signal_id="s", summary="BUY"))
        bus.publish(ev.RiskRejected(signal_id="s", login=1, account="a", reason="Drawdown"))
        bus.publish(ev.TradeOpened(signal_id="s", login=1, account="a", symbol="XAUUSD", ticket_tp1=1, ticket_tp2=2))
        bus.publish(ev.EmergencyCompleted(closed=2, cancelled=1, failed=0))
        bus.publish(ev.MarketUpdated(symbol="XAUUSD", online=True, price=1.0))
        self.assertEqual([r["event"] for r in self.lines()], ["signal_received", "risk_rejected", "trade_opened", "emergency_completed"])

    def test_records_contain_no_secrets_by_construction(self):
        record = audit_record(ev.WorkerFailed(login=1, account="a", error="boom"))
        self.assertEqual(set(record), {"event", "login", "account", "error"})

    def test_audit_files_rotate_without_losing_records(self):
        audit = AuditLog(Path(self.tmp.name) / "rot" / "a.jsonl", max_bytes=400, backups=50)
        self.addCleanup(audit.close)
        for i in range(60):
            audit.write({"event": "order", "n": i, "pad": "x" * 30})
        files = sorted((Path(self.tmp.name) / "rot").glob("a.jsonl*"))
        self.assertGreater(len(files), 2)
        numbers = sorted(json.loads(line)["n"] for f in files for line in f.read_text(encoding="utf-8").splitlines())
        self.assertEqual(numbers, list(range(60)))

    def test_concurrent_writers_never_interleave_lines(self):
        def worker(offset):
            for i in range(50):
                self.audit.write({"event": "order", "n": offset * 100 + i})

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(self.lines()), 200)  # chaque ligne est un JSON valide


class FileLoggingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_rotating_file_handler_in_the_logs_folder(self):
        handler = setup_logging(Path(self.tmp.name) / "logs", max_bytes=500, backups=3)
        self.addCleanup(teardown_logging, handler)
        self.assertIsInstance(handler, logging.handlers.RotatingFileHandler)
        log = logging.getLogger("v2.test.rotation")
        for i in range(60):
            log.warning("ligne %d avec accents é à ü %s", i, "x" * 30)
        handler.flush()
        files = sorted(p.name for p in (Path(self.tmp.name) / "logs").iterdir())
        self.assertEqual(files[0], "signalbot.log")
        self.assertGreaterEqual(len(files), 2)
        self.assertLessEqual(len(files), 4)  # 1 courant + 3 sauvegardes
        self.assertIn("é à ü", (Path(self.tmp.name) / "logs" / "signalbot.log").read_text(encoding="utf-8") + "".join(
            p.read_text(encoding="utf-8") for p in (Path(self.tmp.name) / "logs").glob("signalbot.log.*")))

    def test_setup_is_idempotent(self):
        first = setup_logging(Path(self.tmp.name) / "logs")
        second = setup_logging(Path(self.tmp.name) / "logs")
        self.addCleanup(teardown_logging, second)
        marked = [h for h in logging.getLogger().handlers if getattr(h, "_signalbot_v2_file_handler", False)]
        self.assertEqual(marked, [second])
        self.assertIsNot(first, second)

    def test_secrets_are_masked_in_messages(self):
        handler = setup_logging(Path(self.tmp.name) / "logs")
        self.addCleanup(teardown_logging, handler)
        logging.getLogger("v2.test.secret").warning("connexion password=SuperSecret123 server=FTMO api_hash: abcdef")
        handler.flush()
        text = (Path(self.tmp.name) / "logs" / "signalbot.log").read_text(encoding="utf-8")
        self.assertNotIn("SuperSecret123", text)
        self.assertNotIn("abcdef", text)
        self.assertIn("password=***", text)
        self.assertIn("server=FTMO", text)

    def test_secret_filter_leaves_normal_messages_alone(self):
        record = logging.LogRecord("x", logging.INFO, "f", 1, "ordre %s lots", ("0.10",), None)
        self.assertTrue(SecretFilter().filter(record))
        self.assertEqual(record.getMessage(), "ordre 0.10 lots")


class EventLoggerTests(unittest.TestCase):
    def test_events_become_readable_log_lines_with_levels(self):
        bus = EventBus()
        logger = logging.getLogger("signalbot.test_events")
        EventLogger(bus, logger)
        with self.assertLogs(logger, level=logging.INFO) as logs:
            bus.publish(ev.OrderResultEvent(signal_id="s1", login=1, account="step 1", label="TP1", ok=True, ticket=9,
                                            lots=0.1, price=2000.0, retcode=10009))
            bus.publish(ev.OrderResultEvent(signal_id="s1", login=1, account="step 1", label="TP2", ok=False,
                                            lots=0.1, price=2000.0, retcode=10019, message="No money"))
            bus.publish(ev.EmergencyCompleted(closed=1, cancelled=0, failed=1))
        self.assertEqual([r.split(":")[0] for r in logs.output], ["INFO", "ERROR", "ERROR"])
        self.assertIn("#9 retcode 10009", logs.output[0])
        self.assertIn("10019", logs.output[1])


if __name__ == "__main__":
    unittest.main()
