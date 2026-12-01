import unittest
from dataclasses import replace

from v2.core.models import AccountState, RiskMode, RiskState, SymbolSpec, TradingParams
from v2.core.risk import check_daily_drawdown, floor_to_step, positions_in_engaged_mode, size_trade
from v2.tests.fakes import SPEC, make_account, make_signal

PARAMS = TradingParams()
ENGAGED = TradingParams(risk_mode=RiskMode.ENGAGED, fixed_trade_risk_pct=3.0)


def state(equity=10000.0, date="2026-11-16"):
    return AccountState(equity, equity, "USD", date)


class FloorToStepTests(unittest.TestCase):
    def test_floors_without_float_error(self):
        self.assertEqual(floor_to_step(0.0299, 0.01), 0.02)
        self.assertEqual(floor_to_step(0.07, 0.01), 0.07)  # 0.07 / 0.01 = 7.000000000000001 en flottant
        self.assertEqual(floor_to_step(0.29999, 0.01), 0.29)
        self.assertEqual(floor_to_step(1.99, 0.1), 1.9)
        self.assertEqual(floor_to_step(0.004, 0.01), 0.0)


class DailyDrawdownTests(unittest.TestCase):
    def test_first_call_opens_the_day_with_current_equity(self):
        verdict = check_daily_drawdown(None, 1, state(10000), 4.5)
        self.assertTrue(verdict.allowed)
        self.assertEqual(verdict.state, RiskState(1, "2026-11-16", 10000.0, False))
        self.assertEqual(verdict.drawdown_pct, 0.0)

    def test_drawdown_below_cap_is_allowed(self):
        previous = RiskState(1, "2026-11-16", 10000.0)
        verdict = check_daily_drawdown(previous, 1, state(9600), 4.5)
        self.assertTrue(verdict.allowed)
        self.assertAlmostEqual(verdict.drawdown_pct, 4.0)

    def test_cap_reached_locks_the_day(self):
        previous = RiskState(1, "2026-11-16", 10000.0)
        verdict = check_daily_drawdown(previous, 1, state(9550), 4.5)  # exactement 4.5 % : bloqué
        self.assertFalse(verdict.allowed)
        self.assertTrue(verdict.state.daily_lockout)
        self.assertIn("Drawdown journalier", verdict.reason)

    def test_lockout_persists_even_if_equity_recovers(self):
        locked = RiskState(1, "2026-11-16", 10000.0, daily_lockout=True)
        verdict = check_daily_drawdown(locked, 1, state(10500), 4.5)
        self.assertFalse(verdict.allowed)

    def test_new_server_day_resets_the_state(self):
        locked = RiskState(1, "2026-11-15", 10000.0, daily_lockout=True)
        verdict = check_daily_drawdown(locked, 1, state(9000, "2026-11-16"), 4.5)
        self.assertTrue(verdict.allowed)
        self.assertEqual(verdict.state, RiskState(1, "2026-11-16", 9000.0, False))

    def test_older_server_date_does_not_reset(self):
        previous = RiskState(1, "2026-11-16", 10000.0)
        verdict = check_daily_drawdown(previous, 1, state(9000, "2026-11-15"), 4.5)
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.state.start_of_day_equity, 10000.0)

    def test_unreadable_saved_date_forces_reset(self):
        previous = RiskState(1, "garbage", 10000.0, daily_lockout=True)
        self.assertTrue(check_daily_drawdown(previous, 1, state(9000), 4.5).allowed)

    def test_invalid_server_date_is_rejected(self):
        verdict = check_daily_drawdown(None, 1, state(10000, ""), 4.5)
        self.assertFalse(verdict.allowed)
        self.assertIn("Date serveur", verdict.reason)

    def test_non_positive_start_equity_is_rejected(self):
        verdict = check_daily_drawdown(RiskState(1, "2026-11-16", 0.0), 1, state(100), 4.5)
        self.assertFalse(verdict.allowed)


class SizeTradeStandardTests(unittest.TestCase):
    def setUp(self):
        self.account = make_account(live=True)  # risque 3 %

    def size(self, signal=None, params=PARAMS, spec=SPEC, **kw):
        base = dict(equity=10000.0, entry_price=2000.0, loss_per_lot=1000.0)
        base.update(kw)
        return size_trade(signal or make_signal(), self.account, params, spec, **base)

    def test_lots_follow_account_risk(self):
        decision = self.size()
        self.assertTrue(decision.approved)
        self.assertEqual(decision.risk_amount, 300.0)
        self.assertEqual(decision.lots_total, 0.30)
        self.assertEqual(decision.total_risk_pct, 3.0)
        self.assertFalse(decision.capped)

    def test_tp2_takes_thirty_percent_when_two_targets(self):
        decision = self.size()
        self.assertEqual((decision.lots_tp1, decision.lots_tp2), (0.21, 0.09))
        self.assertAlmostEqual(decision.lots_tp1 + decision.lots_tp2, decision.lots_total)

    def test_single_target_keeps_all_lots_on_tp1(self):
        decision = self.size(make_signal(tps=(2010.0,)))
        self.assertEqual((decision.lots_tp1, decision.lots_tp2), (0.30, 0.0))

    def test_narrow_range_has_no_layering(self):
        decision = self.size(make_signal(entry=(2000.0, 2000.1)))
        self.assertEqual((decision.layer_first, decision.layer_deferred), (0.0, 0.0))

    def test_wide_range_enables_layering(self):
        decision = self.size(make_signal(entry=(1999.0, 2001.0)))
        self.assertEqual((decision.layer_first, decision.layer_deferred), (0.09, 0.06))
        self.assertAlmostEqual(decision.layer_first + 2 * decision.layer_deferred, decision.lots_tp1)

    def test_layering_needs_a_second_target(self):
        decision = self.size(make_signal(entry=(1999.0, 2001.0), tps=(2010.0,)))
        self.assertEqual(decision.layer_first, 0.0)

    def test_tp2_split_skipped_when_too_small(self):
        decision = self.size(equity=100.0)  # risque 3 $ -> 0.003 lot : sous le minimum
        self.assertFalse(decision.approved)
        small = self.size(equity=1000.0, loss_per_lot=1000.0)  # 0.03 lot : TP2 = 0.009 -> 0
        self.assertEqual((small.lots_tp1, small.lots_tp2), (0.03, 0.0))

    def test_lots_capped_at_volume_max(self):
        spec = SymbolSpec(0.01, 0.20, 0.01, 0.01, 2)
        self.assertEqual(self.size(spec=spec).lots_total, 0.20)

    def test_demo_account_uses_its_own_risk(self):
        self.account = make_account(live=False)  # 4.99 %
        self.assertEqual(self.size().risk_amount, 499.0)


class SizeTradeEngagedTests(unittest.TestCase):
    def size(self, account, signal=None, params=ENGAGED):
        return size_trade(signal or make_signal(), account, params, SPEC,
                          equity=10000.0, entry_price=2000.0, loss_per_lot=1000.0)

    def test_positions_count(self):
        self.assertEqual(positions_in_engaged_mode(2), 3)
        self.assertEqual(positions_in_engaged_mode(3), 3)
        self.assertEqual(positions_in_engaged_mode(1), 2)

    def test_live_cap_limits_total_risk_not_each_position(self):
        """Avec 3 % fixe par position, la V1 exposait 9 % sur un compte plafonné à 3 % par trade."""
        decision = self.size(make_account(live=True))
        self.assertTrue(decision.capped)
        self.assertAlmostEqual(decision.risk_pct_per_position, 1.0)
        self.assertAlmostEqual(decision.total_risk_pct, 3.0)
        self.assertEqual(decision.position_lots, 0.10)
        self.assertEqual((decision.lots_tp1, decision.lots_tp2, decision.lots_total), (0.20, 0.10, 0.30))

    def test_fixed_risk_below_cap_is_kept(self):
        decision = self.size(make_account(live=True), params=replace(ENGAGED, fixed_trade_risk_pct=1.0))
        self.assertFalse(decision.capped)
        self.assertEqual(decision.risk_pct_per_position, 1.0)
        self.assertAlmostEqual(decision.total_risk_pct, 3.0)

    def test_single_target_has_two_positions(self):
        decision = self.size(make_account(live=True), make_signal(tps=(2010.0,)))
        self.assertAlmostEqual(decision.risk_pct_per_position, 1.5)
        self.assertEqual((decision.lots_tp1, decision.lots_tp2), (0.30, 0.0))

    def test_mode_is_reported(self):
        self.assertIs(self.size(make_account()).mode, RiskMode.ENGAGED)


class SizeTradeRejectionTests(unittest.TestCase):
    def reject(self, **overrides):
        kw = dict(equity=10000.0, entry_price=2000.0, loss_per_lot=1000.0)
        spec = overrides.pop("spec", SPEC)
        signal = overrides.pop("signal", make_signal())
        kw.update(overrides)
        decision = size_trade(signal, make_account(), PARAMS, spec, **kw)
        self.assertFalse(decision.approved)
        return decision.reason

    def test_rejections(self):
        self.assertIn("Equity", self.reject(equity=0))
        self.assertIn("Prix de marché", self.reject(entry_price=0))
        self.assertIn("Distance au SL nulle", self.reject(signal=make_signal(sl=2000.0)))
        self.assertIn("perte par lot", self.reject(loss_per_lot=None))
        self.assertIn("perte par lot", self.reject(loss_per_lot=0))
        self.assertIn("perte par lot", self.reject(loss_per_lot=-5))
        self.assertIn("Métadonnées", self.reject(spec=SymbolSpec(0.01, 100, 0, 0.01, 2)))
        self.assertIn("Métadonnées", self.reject(spec=SymbolSpec(0.0, 100, 0.01, 0.01, 2)))
        self.assertIn("minimum broker", self.reject(equity=100.0))

    def test_drawdown_is_carried_in_rejections(self):
        decision = size_trade(make_signal(), make_account(), PARAMS, SPEC, equity=0, entry_price=1,
                              loss_per_lot=1, drawdown_pct=2.5)
        self.assertEqual(decision.drawdown_pct, 2.5)


if __name__ == "__main__":
    unittest.main()
