"""Plage horaire, filtre de spread et break-even paramétrable (offset en pips, activation) avant/pendant l'exécution."""
import dataclasses
import unittest
from datetime import datetime, time

from v2.core import events as ev
from v2.core import risk
from v2.core.engine import Engine
from v2.core.models import Side, TradingParams
from v2.core.tracking import CancelOrders, MoveStop, TradeView, break_even_price, evaluate
from v2.tests.fakes import make_account, make_signal, make_trade
from v2.tests.unit.test_engine import EngineTestCase

PARAMS = TradingParams(sniper_wait_s=0.0)
HOURS = dataclasses.replace(PARAMS, trading_hours_enabled=True, trading_hours_range="08:00-21:00")
NOW = 1000.0


def at(hour, minute=0):
    return datetime(2026, 11, 16, hour, minute)


class TradingHoursTests(unittest.TestCase):
    def test_range_parsing_accepts_flexible_input_and_rejects_nonsense(self):
        self.assertEqual(risk.parse_hours_range(" 8:05 - 21:30 "), (time(8, 5), time(21, 30)))
        for bad in ("", "08:00", "08:00-", "8-21", "24:00-06:00", "08:60-09:00", "10:00-10:00", "ab:cd-ef:gh"):
            with self.assertRaises(ValueError, msg=bad):
                risk.parse_hours_range(bad)

    def test_start_is_included_and_end_excluded(self):
        start, end = time(8, 0), time(21, 0)
        self.assertTrue(risk.within_hours(time(8, 0), start, end))
        self.assertTrue(risk.within_hours(time(20, 59), start, end))
        self.assertFalse(risk.within_hours(time(21, 0), start, end))
        self.assertFalse(risk.within_hours(time(7, 59), start, end))

    def test_a_range_crossing_midnight(self):
        start, end = time(22, 0), time(6, 0)
        for hour, expected in ((23, True), (2, True), (5, True), (6, False), (12, False), (22, True)):
            self.assertEqual(risk.within_hours(time(hour, 0), start, end), expected, hour)

    def test_block_reason_only_when_enabled_and_outside(self):
        self.assertEqual(risk.trading_hours_block(PARAMS, at(3)), "")  # désactivé par défaut
        self.assertEqual(risk.trading_hours_block(HOURS, at(10)), "")
        reason = risk.trading_hours_block(HOURS, at(22, 15))
        self.assertIn("[FILTRE] Hors plage horaire de trading (08:00-21:00, il est 22:15)", reason)

    def test_an_invalid_range_blocks_for_safety(self):
        broken = dataclasses.replace(HOURS, trading_hours_range="oups")
        self.assertIn("invalide", risk.trading_hours_block(broken, at(10)))


class EngineHoursTests(EngineTestCase):
    def engine_at(self, params, when):
        self.build(accounts=[make_account(1)])
        self.engine = Engine(self.broker, self.storage, self.bus, params, clock=lambda: when.timestamp())

    def test_signal_outside_the_range_is_rejected_before_any_broker_call(self):
        self.engine_at(HOURS, at(23, 30))
        with self.assertLogs("v2.core.engine", level="WARNING") as logs:
            self.assertTrue(self.engine.handle_signal(make_signal(), self.accounts))
        self.assertEqual((self.broker.run_calls, self.sessions[0].sent), (0, []))
        self.assertEqual(self.storage.signals.status("s1")[0], "rejected")
        self.assertIn("Hors plage horaire", self.emitted(ev.SignalRejected)[0].reason)
        self.assertIn("[FILTRE]", logs.output[0])

    def test_signal_inside_the_range_is_executed(self):
        self.engine_at(HOURS, at(10))
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertTrue(self.sessions[0].sent)

    def test_the_range_can_be_changed_live(self):
        self.engine_at(HOURS, at(23, 30))
        self.engine.set_params(dataclasses.replace(HOURS, trading_hours_range="22:00-06:00"))
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertTrue(self.sessions[0].sent)


class SpreadFilterTests(EngineTestCase):
    def reasons(self):
        return [e.reason for e in self.emitted(ev.RiskRejected)]

    def test_spread_above_the_threshold_blocks_the_opening(self):
        self.build(accounts=[make_account(1)], params=dataclasses.replace(PARAMS, max_spread_points=30), bid=2000.0, ask=2000.5)
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertEqual(self.sessions[0].sent, [])
        self.assertEqual(self.reasons(), ["[FILTRE] Spread trop élevé : 50 pts > 30 pts"])

    def test_spread_equal_to_the_threshold_is_accepted(self):
        self.build(accounts=[make_account(1)], params=dataclasses.replace(PARAMS, max_spread_points=30), bid=2000.0, ask=2000.3)
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertFalse(any("Spread" in r for r in self.reasons()))

    def test_zero_disables_the_filter(self):
        self.build(accounts=[make_account(1)], params=PARAMS, bid=2000.0, ask=2000.5)
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertFalse(any("Spread" in r for r in self.reasons()))

    def test_pure_helper(self):
        tick = type("T", (), {"bid": 1.1000, "ask": 1.1003})()
        params = dataclasses.replace(PARAMS, max_spread_points=20)
        self.assertEqual(risk.spread_block(params, tick, 0.00001), "[FILTRE] Spread trop élevé : 30 pts > 20 pts")
        self.assertEqual(risk.spread_block(params, tick, 0.0), "")  # point inconnu : pas de décision


def view(tp1=False, tp2=True, point=0.01, digits=None):
    return TradeView(tp1, tp2, 2000.0, 2000.0, point, digits)


class BreakEvenOffsetTests(unittest.TestCase):
    def be(self, trade, **changes):
        params = dataclasses.replace(PARAMS, **changes)
        return evaluate(trade, view(), NOW, params)

    def test_buy_break_even_sits_above_the_entry_by_the_offset(self):
        decision = self.be(make_trade(), be_offset_pips=2.0)
        self.assertEqual(decision.actions, (MoveStop(2, 2000.2),))  # 2 pips = 20 points = 0.20
        self.assertTrue(decision.finalize)

    def test_sell_break_even_sits_below_the_entry(self):
        trade = make_trade(side=Side.SELL, tp1_price=1990.0, stop_loss=2010.0)
        self.assertEqual(self.be(trade, be_offset_pips=2.0).actions, (MoveStop(2, 1999.8),))

    def test_zero_offset_is_the_exact_entry_price(self):
        self.assertEqual(self.be(make_trade(), be_offset_pips=0.0).actions, (MoveStop(2, 2000.0),))

    def test_disabled_break_even_leaves_the_stop_alone_but_still_ends_tracking(self):
        trade = make_trade(pending_tickets=(9,))
        decision = self.be(trade, be_auto_enabled=False)
        self.assertEqual(decision.actions, (CancelOrders((9,)),))
        self.assertTrue(decision.finalize)

    def test_price_is_rounded_to_the_symbol_digits(self):
        trade = make_trade(entry_price=2000.123456)
        decision = evaluate(trade, view(digits=2), NOW, dataclasses.replace(PARAMS, be_offset_pips=1.0))
        self.assertEqual(decision.actions, (MoveStop(2, 2000.22),))
        self.assertEqual(break_even_price(trade, 1.0, 0.01), 2000.123456 + 0.1)

    def test_unknown_symbol_spec_postpones_the_break_even_instead_of_guessing(self):
        decision = evaluate(make_trade(), view(point=0.0), NOW, dataclasses.replace(PARAMS, be_offset_pips=1.0))
        self.assertEqual((decision.actions, decision.finalize), ((), False))
        self.assertIn("break-even reporté", decision.notes[0])
        exact = evaluate(make_trade(), view(point=0.0), NOW, dataclasses.replace(PARAMS, be_offset_pips=0.0))
        self.assertEqual(exact.actions, (MoveStop(2, 2000.0),))


class BreakEvenEngineTests(EngineTestCase):
    def tp1_hit(self, params):
        self.build(accounts=[make_account(1)], params=params)
        self.engine.handle_signal(make_signal(), self.accounts)
        session = self.sessions[0]
        session.positions.discard(1001)
        self.assertEqual(self.engine.track_once(self.accounts), 0)
        return session

    def test_the_configured_offset_reaches_the_broker(self):
        session = self.tp1_hit(dataclasses.replace(PARAMS, be_offset_pips=3.0))
        self.assertEqual(session.stops, [(1002, 2000.3)])

    def test_disabled_break_even_sends_no_stop_modification(self):
        session = self.tp1_hit(dataclasses.replace(PARAMS, be_auto_enabled=False))
        self.assertEqual(session.stops, [])


if __name__ == "__main__":
    unittest.main()
