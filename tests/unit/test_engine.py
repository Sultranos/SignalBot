import dataclasses
import unittest

from v2.core import events as ev
from v2.core.engine import Engine
from v2.core.events import EventBus
from v2.core.models import OrderKind, OrderResult, RiskMode, RiskState, Side, TradingParams
from v2.storage import SqliteStorage
from v2.tests.fakes import FakeBroker, FakeSession, make_account, make_signal

PARAMS = TradingParams(sniper_wait_s=0.0)  # pas d'attente réelle dans les tests
ENGAGED = dataclasses.replace(PARAMS, risk_mode=RiskMode.ENGAGED)


class EngineTestCase(unittest.TestCase):
    def build(self, accounts=None, params=PARAMS, **session_kw):
        self.accounts = accounts or [make_account(1, live=True), make_account(2, live=False)]
        self.sessions = [FakeSession(a, **session_kw) for a in self.accounts]
        self.broker = FakeBroker(self.sessions)
        self.storage = SqliteStorage()
        self.addCleanup(self.storage.close)
        self.bus = EventBus()
        self.events, _ = self.bus.queue()
        self.engine = Engine(self.broker, self.storage, self.bus, params, clock=lambda: 1000.0)
        return self.engine

    def emitted(self, *types):
        out = []
        while not self.events.empty():
            event = self.events.get_nowait()
            if not types or isinstance(event, types):
                out.append(event)
        return out


class EntryTests(EngineTestCase):
    def test_signal_is_executed_on_every_active_account_and_audited(self):
        self.build()
        self.assertTrue(self.engine.handle_signal(make_signal(), self.accounts, raw_text="BUY GOLD"))
        live, demo = self.sessions
        self.assertEqual([(r.lots, r.take_profit, r.kind) for r in live.sent],
                         [(0.21, 2010.0, OrderKind.MARKET), (0.09, 2020.0, OrderKind.MARKET)])  # 3 % de 10 000
        self.assertEqual(sum(r.lots for r in demo.sent), 0.49)  # 4.99 %
        self.assertEqual({r.magic for r in live.sent}, {123456})
        self.assertEqual(len(self.storage.orders.for_signal("s1")), 4)
        self.assertEqual(self.storage.signals.status("s1"), ("executed", "2 compte(s)"))
        self.assertEqual(self.broker.run_calls, 1)

    def test_events_describe_the_lifecycle(self):
        self.build()
        self.engine.handle_signal(make_signal(), self.accounts)
        kinds = [type(e).__name__ for e in self.emitted()]
        self.assertEqual(kinds[0], "SignalReceived")
        self.assertEqual(kinds.count("OrderResultEvent"), 4)
        self.assertEqual(kinds.count("TradeOpened"), 2)

    def test_tracked_trade_is_persisted_with_the_first_account_tickets(self):
        self.build()
        self.engine.handle_signal(make_signal(), self.accounts)
        trades = self.storage.trades.list_open()
        self.assertEqual([(t.account_login, t.ticket_tp1, t.ticket_tp2, t.tp1_price) for t in trades],
                         [(1, 1001, 1002, 2010.0), (2, 2001, 2002, 2010.0)])
        self.assertAlmostEqual(trades[0].safe_zone_trigger, 2007.5)

    def test_risk_state_is_saved_by_the_parent(self):
        self.build()
        self.engine.handle_signal(make_signal(), self.accounts)
        state = self.storage.risk.get(1)
        self.assertEqual((state.server_date, state.start_of_day_equity, state.daily_lockout), ("2026-11-16", 10000.0, False))

    def test_duplicate_message_is_ignored_without_any_broker_call(self):
        self.build()
        self.assertTrue(self.engine.handle_signal(make_signal(signal_id="a", message_id=5), self.accounts))
        self.emitted()
        self.assertFalse(self.engine.handle_signal(make_signal(signal_id="b", message_id=5), self.accounts))
        self.assertEqual(self.broker.run_calls, 1)
        self.assertEqual(sum(len(s.sent) for s in self.sessions), 4)
        self.assertEqual([type(e) for e in self.emitted()], [ev.SignalDuplicate])

    def test_no_active_account_rejects_the_signal(self):
        self.build([make_account(1, enabled=False)])
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertEqual(self.broker.run_calls, 0)
        self.assertEqual(self.storage.signals.status("s1")[0], "rejected")
        self.assertEqual([e.reason for e in self.emitted(ev.SignalRejected)], ["Aucun compte actif"])

    def test_disabled_accounts_are_skipped(self):
        self.build([make_account(1), make_account(2, enabled=False)])
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertEqual([len(s.sent) for s in self.sessions], [2, 0])

    def test_worker_failure_on_one_account_does_not_stop_the_others_and_is_never_retried(self):
        self.build()
        self.broker.fail_logins = {1}
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertEqual([len(s.sent) for s in self.sessions], [0, 2])
        self.assertEqual(self.broker.run_calls, 1)
        failed = self.emitted(ev.WorkerFailed)
        self.assertEqual([(e.login, e.error) for e in failed], [(1, "worker en échec")])

    def test_broker_exception_is_contained(self):
        self.build()
        self.broker.run = lambda func, jobs: (_ for _ in ()).throw(RuntimeError("pool cassé"))  # type: ignore[assignment]
        self.assertTrue(self.engine.handle_signal(make_signal(), self.accounts))
        self.assertEqual(self.storage.signals.status("s1")[0], "error")
        self.assertIn("pool cassé", self.emitted(ev.SignalRejected)[0].reason)

    def test_broker_symbol_mapping_is_applied(self):
        self.build()
        engine = Engine(self.broker, self.storage, self.bus, PARAMS, resolve_symbol=lambda s: "XAUUSD.m")
        engine.handle_signal(make_signal(), self.accounts)
        self.assertEqual({r.symbol for s in self.sessions for r in s.sent}, {"XAUUSD.m"})

    def test_drawdown_lock_blocks_orders_and_is_persisted(self):
        self.build(accounts=[make_account(1, live=True)], equity=9500.0)
        self.storage.risk.save(RiskState(1, "2026-11-16", 10000.0))  # -5 % : au-delà des 4.5 %
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertEqual(self.sessions[0].sent, [])
        self.assertTrue(self.storage.risk.get(1).daily_lockout)
        rejected = self.emitted(ev.RiskRejected)
        self.assertEqual(len(rejected), 1)
        self.assertIn("Drawdown", rejected[0].reason)
        self.assertEqual(self.storage.signals.status("s1")[0], "no_order")

    def test_lockout_persists_across_signals(self):
        self.build(accounts=[make_account(1, live=True)])
        self.storage.risk.save(RiskState(1, "2026-11-16", 10000.0, daily_lockout=True))
        self.engine.handle_signal(make_signal(signal_id="a", message_id=1), self.accounts)
        self.engine.handle_signal(make_signal(signal_id="b", message_id=2), self.accounts)
        self.assertEqual(self.sessions[0].sent, [])

    def test_unavailable_market_data_is_reported_not_crashed(self):
        self.build(accounts=[make_account(1)])
        self.sessions[0].tick = lambda symbol: None  # type: ignore[assignment]
        self.engine.handle_signal(make_signal(), self.accounts)
        errors = [e for e in self.emitted(ev.TradeUpdated) if e.level == "ERROR"]
        self.assertIn("indisponibles", errors[0].message)

    def test_params_are_applied_per_batch(self):
        engine = self.build(accounts=[make_account(1, live=True)])
        engine.handle_signal(make_signal(signal_id="a", message_id=1), self.accounts)
        self.assertEqual(len(self.sessions[0].sent), 2)  # standard : TP1 + TP2
        engine.set_params(ENGAGED)
        engine.handle_signal(make_signal(signal_id="b", message_id=2), self.accounts)
        self.assertEqual(len(self.sessions[0].sent), 3)  # engagé : une seule position immédiate de plus
        trade = self.storage.trades.list_open()[-1]
        self.assertEqual([f.label for f in trade.deferred], ["TP1-P2", "TP2-P3"])

    def test_engaged_mode_total_risk_stays_within_live_cap(self):
        self.build(accounts=[make_account(1, live=True)], params=ENGAGED)
        self.engine.handle_signal(make_signal(), self.accounts)
        request = self.sessions[0].sent[0]
        trade = self.storage.trades.list_open()[0]
        total_lots = request.lots + sum(f.lots for f in trade.deferred)
        self.assertAlmostEqual(total_lots * 1000 / 10000 * 100, 3.0)

    def test_margin_error_on_first_leg_stops_everything(self):
        self.build(accounts=[make_account(1)])
        self.sessions[0].margin_on_send = {1}
        self.engine.handle_signal(make_signal(entry=(1999.0, 2001.0)), self.accounts)
        self.assertEqual(len(self.sessions[0].sent), 1)  # pas d'insistance sur les ordres suivants
        self.assertEqual(self.storage.trades.list_open(), [])
        self.assertTrue(any("Marge insuffisante" in e.message for e in self.emitted(ev.TradeUpdated)))

    def test_margin_error_on_second_leg_opens_nothing_else_and_schedules_no_fraction(self):
        self.build(accounts=[make_account(1)])
        self.sessions[0].margin_on_send = {2}
        self.engine.handle_signal(make_signal(entry=(1999.0, 2001.0)), self.accounts)  # layering : P1 puis TP2
        self.assertEqual(len(self.sessions[0].sent), 2)  # P1 passé, TP2 refusé, rien d'autre tenté
        self.assertEqual(self.storage.trades.list_open(), [])  # reste une position TP1 avec son SL/TP côté broker
        self.assertTrue(any("Marge insuffisante" in e.message for e in self.emitted(ev.TradeUpdated)))

    def test_sell_signal(self):
        self.build(accounts=[make_account(1)])
        self.engine.handle_signal(make_signal(side=Side.SELL), self.accounts)
        self.assertEqual({r.side for r in self.sessions[0].sent}, {Side.SELL})
        self.assertEqual([r.take_profit for r in self.sessions[0].sent], [1990.0, 1980.0])

    def test_incoherent_stops_never_reach_the_broker(self):
        self.build(accounts=[make_account(1)], bid=2020.0, ask=2020.0)
        self.engine.handle_signal(make_signal(entry=(2019.9, 2020.0), tps=(2010.0, 2030.0), sl=2015.0), self.accounts)
        # BUY à 2020 avec TP1=2010 < prix : refusé avant envoi
        self.assertEqual([r.take_profit for r in self.sessions[0].sent], [2030.0])
        failed = [e for e in self.emitted(ev.OrderResultEvent) if not e.ok]
        self.assertIn("incohérence", failed[0].message)


class TrackingTests(EngineTestCase):
    def open_trade(self, **kw):
        self.build(accounts=[make_account(1)], **kw)
        self.engine.handle_signal(make_signal(), self.accounts)
        self.emitted()
        return self.sessions[0]

    def test_silence_without_tracked_trades(self):
        self.build()
        self.assertEqual(self.engine.track_once(self.accounts), 0)
        self.assertEqual(self.broker.run_calls, 0)  # aucun appel broker au repos
        self.assertEqual(self.broker.holds, [frozenset()])  # et les sessions sont libérées

    def test_sessions_are_held_while_a_trade_is_tracked(self):
        self.open_trade()
        self.assertEqual(self.engine.track_once(self.accounts), 1)
        self.assertEqual(self.broker.holds[-1], frozenset({1}))

    def test_nothing_changes_while_price_stays_flat(self):
        session = self.open_trade()
        before = self.storage.trades.list_open()
        self.engine.track_once(self.accounts)
        self.assertEqual(self.storage.trades.list_open(), before)
        self.assertEqual((session.closed, session.stops), ([], []))

    def test_safe_zone_activation_then_retracement_closes_the_trade(self):
        session = self.open_trade()
        session.bid = session.ask = 2008.0
        self.engine.track_once(self.accounts)
        trade = self.storage.trades.list_open()[0]
        self.assertEqual((trade.safe_zone_active, trade.peak_price), (True, 2008.0))
        session.bid = session.ask = 2007.0  # recul de 1.0 > 0.2 (20 points)
        self.assertEqual(self.engine.track_once(self.accounts), 0)
        self.assertEqual(sorted(session.closed), [1001, 1002])
        self.assertEqual(self.broker.holds[-1], frozenset())
        closed = self.emitted(ev.TradeClosed)
        self.assertEqual(len(closed), 1)
        self.assertIn("Zone Sûre", closed[0].reason)

    def test_tp1_closed_moves_tp2_to_break_even_and_ends_tracking(self):
        session = self.open_trade()
        session.positions.discard(1001)  # TP1 touché côté broker
        self.assertEqual(self.engine.track_once(self.accounts), 0)
        self.assertEqual(session.stops, [(1002, 2000.1)])  # entrée 2000 + offset par défaut de 1 pip (0.1)
        self.assertTrue(any("Break Even" in e.message for e in self.emitted(ev.TradeUpdated)))

    def test_trade_fully_closed_by_the_broker_leaves_tracking(self):
        session = self.open_trade()
        session.positions.clear()
        self.assertEqual(self.engine.track_once(self.accounts), 0)
        self.assertEqual(session.stops, [])

    def test_unknown_position_state_postpones_tracking(self):
        session = self.open_trade()
        session.is_position_open = lambda ticket: None  # type: ignore[assignment]
        self.assertEqual(self.engine.track_once(self.accounts), 1)
        self.assertEqual(len(self.storage.trades.list_open()), 1)

    def test_worker_failure_keeps_the_trade_and_the_session(self):
        self.open_trade()
        self.broker.fail_logins = {1}
        self.assertEqual(self.engine.track_once(self.accounts), 1)
        self.assertEqual(self.broker.holds[-1], frozenset({1}))
        self.assertEqual(len(self.emitted(ev.WorkerFailed)), 1)

    def test_trade_of_an_unknown_account_is_ignored_safely(self):
        self.open_trade()
        self.assertEqual(self.engine.track_once([make_account(99)]), 1)
        self.assertEqual(self.broker.run_calls, 1)  # uniquement l'entrée

    def make_due(self, **kw):
        """Rend la 1re fraction différée échue et le prix plus avantageux que la 1re fraction."""
        session = self.open_trade(**kw)
        trade = self.storage.trades.list_open()[0]
        due = tuple(dataclasses.replace(f, due=0.0) for f in trade.deferred)
        self.storage.trades.save(trade.replace(deferred=due))
        session.bid = session.ask = 1999.0
        return session

    def test_deferred_fraction_is_opened_when_due_and_price_is_better(self):
        self.build(accounts=[make_account(1)], params=ENGAGED)
        self.engine.handle_signal(make_signal(), self.accounts)
        session = self.sessions[0]
        trade = self.storage.trades.list_open()[0]
        self.storage.trades.save(trade.replace(deferred=tuple(dataclasses.replace(f, due=0.0) for f in trade.deferred)))
        session.bid = session.ask = 1999.0
        self.engine.track_once(self.accounts)
        updated = self.storage.trades.list_open()[0]
        self.assertEqual(updated.deferred, ())
        self.assertEqual(len(updated.pending_tickets), 2)
        self.assertEqual(updated.ticket_tp2, session.next_ticket - 1)  # la fraction TP2 devient le ticket TP2
        self.assertEqual([r.take_profit for r in session.sent[1:]], [2010.0, 2020.0])

    def test_margin_error_on_a_deferred_fraction_cancels_the_remaining_ones(self):
        self.build(accounts=[make_account(1)], params=ENGAGED)
        self.engine.handle_signal(make_signal(), self.accounts)
        session = self.sessions[0]
        session.margin_on_send = {2}  # la 1re fraction différée est refusée
        trade = self.storage.trades.list_open()[0]
        self.storage.trades.save(trade.replace(deferred=tuple(dataclasses.replace(f, due=0.0) for f in trade.deferred)))
        session.bid = session.ask = 1999.0
        self.engine.track_once(self.accounts)
        self.assertEqual(len(session.sent), 2)  # aucune 2e tentative : "3 essais inutiles" évités
        self.assertEqual(self.storage.trades.list_open()[0].deferred, ())
        self.assertTrue(any("Marge insuffisante" in e.message for e in self.emitted(ev.TradeUpdated)))

    def test_failed_fraction_is_retried_then_abandoned(self):
        self.build(accounts=[make_account(1)], params=ENGAGED)
        self.engine.handle_signal(make_signal(), self.accounts)
        session = self.sessions[0]
        session.send = lambda request: OrderResult(False, message="requote")  # type: ignore[assignment]
        trade = self.storage.trades.list_open()[0]
        only = (dataclasses.replace(trade.deferred[0], due=0.0),)
        self.storage.trades.save(trade.replace(deferred=only))
        session.bid = session.ask = 1999.0
        for expected in (1, 2):
            self.engine.track_once(self.accounts)
            self.assertEqual(self.storage.trades.list_open()[0].deferred[0].retries, expected)
        self.engine.track_once(self.accounts)
        self.assertEqual(self.storage.trades.list_open()[0].deferred, ())


if __name__ == "__main__":
    unittest.main()
