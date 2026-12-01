import dataclasses
import threading
import unittest

from v2.core import events as ev
from v2.core import tracking
from v2.core.engine import Engine, EmergencyOutcome
from v2.core.events import EventBus
from v2.core.maintenance import EmergencyJob, SlUpdateJob, run_emergency, run_sl_update
from v2.core.models import PendingOrderInfo, PositionInfo, RiskMode, Side, SlUpdate, TradingParams
from v2.core.pipeline import EntryJob, run_entry
from v2.storage import SqliteStorage
from v2.tests.fakes import FakeBroker, FakeSession, make_account, make_signal

PARAMS = TradingParams(sniper_wait_s=0.0)
ENGAGED = dataclasses.replace(PARAMS, risk_mode=RiskMode.ENGAGED)


def position(ticket, *, symbol="XAUUSD", sl=1990.0, magic=123456, side=Side.BUY):
    return PositionInfo(ticket, symbol, side, 0.1, sl, 2010.0, magic)


class PureLogicTests(unittest.TestCase):
    def test_sl_plan_targets_only_the_bots_positions_with_a_different_stop(self):
        positions = [position(1, sl=1990.0), position(2, sl=1995.0), position(3, magic=999), position(4, sl=1995.004)]
        plan = tracking.plan_sl_update(positions, 1995.0, 123456, lambda symbol: 2)
        self.assertEqual([(p.ticket, sl) for p, sl in plan.moves], [(1, 1995.0)])
        self.assertEqual(plan.matched, 3)  # la position d'un autre magic number n'est pas comptée

    def test_sl_is_rounded_to_each_symbols_digits(self):
        positions = [position(1, symbol="EURUSD", sl=1.0), position(2, symbol="XAUUSD", sl=1.0)]
        plan = tracking.plan_sl_update(positions, 1.234567, 123456, lambda s: 5 if s == "EURUSD" else 2)
        self.assertEqual([(p.ticket, sl) for p, sl in plan.moves], [(1, 1.23457), (2, 1.23)])

    def test_emergency_targets(self):
        positions = [position(1), position(2, magic=999)]
        orders = [PendingOrderInfo(10, "XAUUSD", 123456), PendingOrderInfo(11, "XAUUSD", 999)]
        self.assertEqual(tracking.select_emergency_targets(positions, orders, 123456), ((1,), (10,)))
        self.assertEqual(tracking.select_emergency_targets([], [], 123456), ((), ()))

    def test_trade_adopts_the_new_stop(self):
        from v2.tests.fakes import make_trade
        self.assertEqual(tracking.apply_sl_update(make_trade(), 1995.0).stop_loss, 1995.0)


class MaintenanceTestCase(unittest.TestCase):
    def build(self, accounts=None, params=PARAMS):
        self.accounts = accounts or [make_account(1, live=True), make_account(2, live=False)]
        self.sessions = [FakeSession(a) for a in self.accounts]
        self.broker = FakeBroker(self.sessions)
        self.storage = SqliteStorage()
        self.addCleanup(self.storage.close)
        self.bus = EventBus()
        self.events, _ = self.bus.queue()
        self.engine = Engine(self.broker, self.storage, self.bus, params)
        return self.engine

    def emitted(self, *types):
        out = []
        while not self.events.empty():
            event = self.events.get_nowait()
            if not types or isinstance(event, types):
                out.append(event)
        return out

    def open_trades(self, **signal_kw):
        self.engine.handle_signal(make_signal(**signal_kw), self.accounts)
        self.emitted()


class SlUpdateTests(MaintenanceTestCase):
    def test_new_sl_is_applied_to_every_position_of_every_account(self):
        self.build()
        self.open_trades()
        self.assertTrue(self.engine.handle_sl_update(SlUpdate(1995.0, "XAUUSD"), self.accounts))
        for session in self.sessions:
            self.assertEqual(sorted(sl for _, sl in session.stops), [1995.0, 1995.0])
            self.assertEqual({i.stop_loss for i in session.infos.values()}, {1995.0})
        updated = self.emitted(ev.SlUpdated)
        self.assertEqual([(e.login, e.updated, e.failed, e.new_sl) for e in updated], [(1, 2, 0, 1995.0), (2, 2, 0, 1995.0)])

    def test_tracked_trades_follow_the_new_stop(self):
        self.build([make_account(1)])
        self.open_trades()
        self.engine.handle_sl_update(SlUpdate(1995.0), self.accounts)
        self.assertEqual([t.stop_loss for t in self.storage.trades.list_open()], [1995.0])

    def test_future_fractions_use_the_new_stop(self):
        self.build([make_account(1)], params=ENGAGED)
        self.open_trades()
        self.engine.handle_sl_update(SlUpdate(1995.0), self.accounts)
        trade = self.storage.trades.list_open()[0]
        self.storage.trades.save(trade.replace(deferred=tuple(dataclasses.replace(f, due=0.0) for f in trade.deferred)))
        self.sessions[0].bid = self.sessions[0].ask = 1999.0
        self.engine.track_once(self.accounts)
        self.assertEqual({r.stop_loss for r in self.sessions[0].sent[1:]}, {1995.0})

    def test_without_symbol_all_bot_positions_are_updated_but_never_foreign_ones(self):
        self.build([make_account(1)])
        self.open_trades()
        foreign = position(777, magic=999, sl=1900.0)
        self.sessions[0].infos[777] = foreign
        self.sessions[0].positions.add(777)
        self.engine.handle_sl_update(SlUpdate(1995.0), self.accounts)
        self.assertNotIn(777, [t for t, _ in self.sessions[0].stops])
        self.assertEqual(self.sessions[0].infos[777].stop_loss, 1900.0)

    def test_symbol_filter_uses_the_broker_symbol(self):
        self.build([make_account(1)])
        self.engine = Engine(self.broker, self.storage, self.bus, PARAMS, resolve_symbol=lambda name: "GOLD.m")
        self.open_trades()
        other = position(500, symbol="EURUSD", sl=1.0)
        self.sessions[0].infos[500] = other
        self.sessions[0].positions.add(500)
        self.engine.handle_sl_update(SlUpdate(1995.0, "XAUUSD"), self.accounts)
        self.assertEqual(sorted(t for t, _ in self.sessions[0].stops), [1001, 1002])  # GOLD.m uniquement
        self.assertEqual(self.sessions[0].infos[500].stop_loss, 1.0)

    def test_positions_already_at_the_stop_are_not_modified(self):
        self.build([make_account(1)])
        self.open_trades(sl=1995.0, tps=(2010.0, 2020.0))
        self.engine.handle_sl_update(SlUpdate(1995.0), self.accounts)
        self.assertEqual(self.sessions[0].stops, [])
        self.assertEqual(self.emitted(ev.SlUpdated)[0].updated, 2)

    def test_no_position_is_reported_as_a_warning(self):
        self.build([make_account(1)])
        self.engine.handle_sl_update(SlUpdate(1995.0), self.accounts)
        warnings = [e for e in self.emitted(ev.TradeUpdated) if e.level == "WARNING"]
        self.assertIn("aucune position", warnings[0].message)

    def test_a_failed_modification_is_reported_and_counted(self):
        self.build([make_account(1)])
        self.open_trades()
        original = self.sessions[0].modify_stop

        def flaky(ticket, price):
            from v2.core.models import OrderResult
            return OrderResult(False, message="invalid stops") if ticket == 1001 else original(ticket, price)

        self.sessions[0].modify_stop = flaky
        self.engine.handle_sl_update(SlUpdate(1995.0), self.accounts)
        event = self.emitted(ev.SlUpdated)[0]
        self.assertEqual((event.updated, event.failed), (1, 1))

    def test_worker_failure_and_disabled_accounts(self):
        self.build([make_account(1), make_account(2, enabled=False)])
        self.open_trades()
        self.broker.fail_logins = {1}
        self.engine.handle_sl_update(SlUpdate(1995.0), self.accounts)
        self.assertEqual(len(self.emitted(ev.WorkerFailed)), 1)
        self.assertEqual(self.sessions[1].stops, [])

    def test_sl_update_is_ignored_during_an_emergency(self):
        self.build([make_account(1)])
        self.engine._emergency.set()
        self.assertFalse(self.engine.handle_sl_update(SlUpdate(1995.0), self.accounts))
        self.assertEqual(self.broker.run_calls, 0)

    def test_sessions_are_synchronised_after_an_update(self):
        self.build([make_account(1)])
        self.open_trades()
        self.engine.handle_sl_update(SlUpdate(1995.0), self.accounts)
        self.assertEqual(self.broker.holds[-1], frozenset({1}))


class EmergencyTests(MaintenanceTestCase):
    def test_everything_of_the_bot_is_closed_on_every_account(self):
        self.build()
        self.open_trades()
        self.sessions[0].orders[900] = PendingOrderInfo(900, "XAUUSD", 123456)
        self.sessions[0].orders[901] = PendingOrderInfo(901, "XAUUSD", 999)  # ordre d'un autre système
        self.sessions[0].infos[800] = position(800, magic=999)
        self.sessions[0].positions.add(800)
        outcome = self.engine.close_all_positions(self.accounts)
        self.assertEqual(outcome, EmergencyOutcome(closed=4, cancelled=1, failed=0))
        self.assertEqual(sorted(self.sessions[0].closed), [1001, 1002])
        self.assertEqual(self.sessions[0].cancelled, [900])
        self.assertIn(800, self.sessions[0].positions)  # position étrangère intacte
        self.assertEqual(self.storage.trades.list_open(), [])
        done = self.emitted(ev.EmergencyCompleted)
        self.assertEqual([(e.closed, e.cancelled, e.failed) for e in done], [(4, 1, 0)])

    def test_it_runs_with_priority_aborts_pending_work_then_releases_everything(self):
        self.build()
        self.open_trades()
        self.engine.close_all_positions(self.accounts)
        self.assertEqual(self.broker.priorities[-1], True)
        self.assertEqual(self.broker.abort_calls, ["abort", "clear"])
        self.assertFalse(any(s.abort for s in self.sessions))
        self.assertFalse(self.engine.emergency_active)
        self.assertEqual(self.broker.holds[-1], frozenset())  # plus de trade : sessions libérées

    def test_disabled_accounts_are_also_covered(self):
        self.build([make_account(1), make_account(2, enabled=False)])
        self.sessions[1].infos[5] = position(5)
        self.sessions[1].positions.add(5)
        self.assertEqual(self.engine.close_all_positions(self.accounts).closed, 1)

    def test_a_failed_close_keeps_that_accounts_tracking_only(self):
        self.build()
        self.open_trades()
        self.sessions[0].fail_close = {1002}
        outcome = self.engine.close_all_positions(self.accounts)
        self.assertEqual((outcome.closed, outcome.failed), (3, 1))
        self.assertEqual([t.account_login for t in self.storage.trades.list_open()], [1])
        self.assertTrue(any("Fermeture d'urgence" in e.message for e in self.emitted(ev.TradeUpdated)))
        self.assertEqual(self.broker.holds[-1], frozenset({1}))

    def test_worker_failure_counts_as_a_failure(self):
        self.build()
        self.open_trades()
        self.broker.fail_logins = {2}
        outcome = self.engine.close_all_positions(self.accounts)
        self.assertEqual((outcome.closed, outcome.failed), (2, 1))
        self.assertEqual([t.account_login for t in self.storage.trades.list_open()], [2])

    def test_unreadable_positions_are_a_failure(self):
        self.build([make_account(1)])
        self.sessions[0].open_positions = lambda symbol=None: None  # type: ignore[assignment]
        self.assertEqual(self.engine.close_all_positions(self.accounts).failed, 1)

    def test_signals_arriving_during_an_emergency_are_rejected(self):
        self.build([make_account(1)])
        late = {}
        original_run = self.broker.run

        def run(func, jobs, *, priority=False):
            if func is run_emergency:
                late["result"] = self.engine.handle_signal(make_signal(signal_id="late", message_id=99), self.accounts)
            return original_run(func, jobs, priority=priority)

        self.broker.run = run  # type: ignore[assignment]
        self.engine.close_all_positions(self.accounts)
        self.assertTrue(late["result"])
        self.assertEqual(self.storage.signals.status("late")[0], "rejected")
        self.assertEqual(self.sessions[0].sent, [])
        self.assertEqual([e.reason for e in self.emitted(ev.SignalRejected)], ["Fermeture d'urgence en cours"])

    def test_a_second_emergency_during_the_first_is_ignored(self):
        self.build([make_account(1)])
        nested = {}
        original_run = self.broker.run

        def run(func, jobs, *, priority=False):
            if func is run_emergency and "done" not in nested:
                nested["done"] = True
                nested["second"] = self.engine.close_all_positions(self.accounts)
            return original_run(func, jobs, priority=priority)

        self.broker.run = run  # type: ignore[assignment]
        self.assertIsNotNone(self.engine.close_all_positions(self.accounts))
        self.assertIsNone(nested["second"])

    def test_tracking_does_nothing_while_the_emergency_runs(self):
        self.build([make_account(1)])
        self.open_trades()
        seen = {}
        original_run = self.broker.run

        def run(func, jobs, *, priority=False):
            if func is run_emergency:
                before = self.broker.run_calls
                seen["tracked"] = self.engine.track_once(self.accounts)
                seen["calls"] = self.broker.run_calls - before
            return original_run(func, jobs, priority=priority)

        self.broker.run = run  # type: ignore[assignment]
        self.engine.close_all_positions(self.accounts)
        self.assertEqual((seen["tracked"], seen["calls"]), (1, 0))

    def test_emergency_is_not_blocked_by_a_signal_batch_in_progress(self):
        """Le moteur ne tient aucun verrou pendant un lot : l'urgence passe pendant qu'un signal est en cours."""
        self.build([make_account(1)])
        entered, release = threading.Event(), threading.Event()
        original_run = self.broker.run

        def run(func, jobs, *, priority=False):
            if func is run_entry:
                entered.set()
                release.wait(5)
            return original_run(func, jobs, priority=priority)

        self.broker.run = run  # type: ignore[assignment]
        signal_thread = threading.Thread(target=lambda: self.engine.handle_signal(make_signal(), self.accounts))
        signal_thread.start()
        self.assertTrue(entered.wait(5))
        result = {}
        emergency_thread = threading.Thread(target=lambda: result.update(outcome=self.engine.close_all_positions(self.accounts)))
        emergency_thread.start()
        emergency_thread.join(3)
        self.assertFalse(emergency_thread.is_alive(), "l'urgence est restée bloquée derrière le lot de signaux")
        self.assertEqual(result["outcome"], EmergencyOutcome(0, 0, 0))
        release.set()
        signal_thread.join(5)


class AbortTests(unittest.TestCase):
    def test_entry_stops_before_any_order_when_aborted(self):
        session = FakeSession(make_account(1))
        session.abort = True
        report = run_entry(session, EntryJob(make_signal(), PARAMS))
        self.assertEqual((session.sent, report.legs), ([], ()))
        self.assertIn("Interrompu", report.error)

    def test_abort_during_the_sniper_wait_sends_nothing(self):
        session = FakeSession(make_account(1), bid=2009.0, ask=2009.0)  # hors de la zone favorable : le sniper attend
        calls = []

        def sleep(seconds):
            calls.append(seconds)
            session.abort = True  # l'urgence tombe pendant l'attente

        report = run_entry(session, EntryJob(make_signal(entry=(1990.0, 2010.0), sl=1980.0), TradingParams(sniper_wait_s=15)),
                           sleep=sleep, monotonic=lambda: 0.0)
        self.assertEqual((calls, session.sent, report.legs), ([0.25], [], ()))

    def test_abort_between_two_orders_stops_the_remaining_ones(self):
        session = FakeSession(make_account(1))
        session.on_send = lambda s, request: setattr(s, "abort", True)
        report = run_entry(session, EntryJob(make_signal(), PARAMS))
        self.assertEqual(len(session.sent), 1)
        self.assertEqual(len(report.legs), 1)

    def test_deferred_fractions_are_not_opened_when_aborted(self):
        from v2.core.pipeline import TrackingJob, run_tracking
        from v2.core.models import DeferredFraction
        from v2.tests.fakes import make_trade
        session = FakeSession(make_account(1), bid=1999.0, ask=1999.0)
        session.positions.update({1, 2})
        session.abort = True
        trade = make_trade(deferred=(DeferredFraction("TP1-P2", 0.1, 0.0, 2010.0, "TP1"),))
        run_tracking(session, TrackingJob((trade,), PARAMS), now=lambda: 10.0)
        self.assertEqual(session.sent, [])


class SessionHoldTests(MaintenanceTestCase):
    def test_session_is_held_exactly_while_a_trade_is_tracked(self):
        self.build([make_account(1)])
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertEqual(self.broker.holds[-1], frozenset({1}))
        self.engine.track_once(self.accounts)
        self.assertEqual(self.broker.holds[-1], frozenset({1}))
        self.sessions[0].positions.clear()  # le broker a tout clôturé
        self.engine.track_once(self.accounts)
        self.assertEqual(self.broker.holds[-1], frozenset())

    def test_no_trade_means_no_held_session(self):
        self.build([make_account(1)])
        self.engine.handle_signal(make_signal(tps=(2010.0,)), self.accounts)  # un seul TP : rien à suivre
        self.assertEqual(self.broker.holds[-1], frozenset())


if __name__ == "__main__":
    unittest.main()
