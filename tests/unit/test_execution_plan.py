import unittest

from v2.core.execution_plan import (
    build_plan, build_request, check_stops, resolve_entry_order, sniper_accepts, sniper_threshold,
    with_sniper_price,
)
from v2.core.models import OrderKind, RiskMode, Side, Tick, TradingParams
from v2.core.risk import size_trade
from v2.tests.fakes import SPEC, make_account, make_signal

PARAMS = TradingParams()
ENGAGED = TradingParams(risk_mode=RiskMode.ENGAGED)


def decide(signal, params=PARAMS, account=None):
    return size_trade(signal, account or make_account(), params, SPEC, equity=10000.0,
                      entry_price=2000.0, loss_per_lot=1000.0)


class ResolveEntryOrderTests(unittest.TestCase):
    def test_buy(self):
        tick = lambda ask: Tick(ask - 0.1, ask)
        self.assertEqual(resolve_entry_order(Side.BUY, 2000, 2005, tick(2002), 0.2), (OrderKind.MARKET, 2002))
        self.assertEqual(resolve_entry_order(Side.BUY, 2000, 2005, tick(2010), 0.2), (OrderKind.LIMIT, 2005))
        self.assertEqual(resolve_entry_order(Side.BUY, 2000, 2005, tick(1990), 0.2), (OrderKind.STOP, 2000))

    def test_sell(self):
        tick = lambda bid: Tick(bid, bid + 0.1)
        self.assertEqual(resolve_entry_order(Side.SELL, 2000, 2005, tick(2002), 0.2), (OrderKind.MARKET, 2002))
        self.assertEqual(resolve_entry_order(Side.SELL, 2000, 2005, tick(1990), 0.2), (OrderKind.LIMIT, 2000))
        self.assertEqual(resolve_entry_order(Side.SELL, 2000, 2005, tick(2010), 0.2), (OrderKind.STOP, 2005))

    def test_tolerance_extends_the_zone(self):
        self.assertEqual(resolve_entry_order(Side.BUY, 2000, 2005, Tick(2005.1, 2005.2), 0.3)[0], OrderKind.MARKET)
        self.assertEqual(resolve_entry_order(Side.BUY, 2000, 2005, Tick(2005.1, 2005.2), 0.1)[0], OrderKind.LIMIT)


class CheckStopsTests(unittest.TestCase):
    def test_valid(self):
        self.assertIsNone(check_stops(Side.BUY, 2000, 1990, 2010))
        self.assertIsNone(check_stops(Side.SELL, 2000, 2010, 1990))

    def test_invalid(self):
        self.assertIn("SL", check_stops(Side.BUY, 2000, 2001, 2010))
        self.assertIn("TP", check_stops(Side.BUY, 2000, 1990, 1999))
        self.assertIn("SL", check_stops(Side.SELL, 2000, 1999, 1990))
        self.assertIn("TP", check_stops(Side.SELL, 2000, 2010, 2001))


class SniperTests(unittest.TestCase):
    def test_threshold(self):
        self.assertAlmostEqual(sniper_threshold(Side.BUY, 2000, 2010, 0.8), 2008.0)
        self.assertAlmostEqual(sniper_threshold(Side.SELL, 2000, 2010, 0.8), 2002.0)
        self.assertIsNone(sniper_threshold(Side.BUY, 2000, 2000, 0.8))

    def test_accepts(self):
        self.assertTrue(sniper_accepts(Side.BUY, 2007, 2008))
        self.assertFalse(sniper_accepts(Side.BUY, 2009, 2008))
        self.assertTrue(sniper_accepts(Side.SELL, 2003, 2002))
        self.assertFalse(sniper_accepts(Side.SELL, 2001, 2002))


class StandardPlanTests(unittest.TestCase):
    tick = Tick(2000.0, 2000.0)

    def test_market_plan_with_two_targets(self):
        signal = make_signal()
        plan = build_plan(signal, decide(signal), PARAMS, SPEC, self.tick)
        self.assertEqual([(o.label, o.lots, o.take_profit, o.kind, o.price) for o in plan.orders],
                         [("TP1", 0.21, 2010.0, OrderKind.MARKET, 2000.0), ("TP2", 0.09, 2020.0, OrderKind.MARKET, 2000.0)])
        self.assertEqual((plan.deferred, plan.sniper, plan.tp1_label), ((), True, "TP1"))

    def test_pending_plan_has_no_sniper_wait(self):
        signal = make_signal(entry=(1994.9, 1995.0), sl=1980.0)  # zone étroite : pas de layering
        plan = build_plan(signal, decide(signal), PARAMS, SPEC, self.tick)  # ask 2000 > entry_max : LIMIT
        self.assertEqual({o.kind for o in plan.orders}, {OrderKind.LIMIT})
        self.assertEqual({o.price for o in plan.orders}, {1995.0})
        self.assertFalse(plan.sniper)

    def test_wide_range_enters_at_market_even_outside_the_zone(self):
        """Comportement V1 conservé : le layering ne tient pas compte de la position du prix dans la zone."""
        signal = make_signal(entry=(1990.0, 1995.0), sl=1980.0)
        plan = build_plan(signal, decide(signal), PARAMS, SPEC, self.tick)
        self.assertEqual({o.kind for o in plan.orders}, {OrderKind.MARKET})

    def test_single_target_plan(self):
        signal = make_signal(tps=(2010.0,))
        plan = build_plan(signal, decide(signal), PARAMS, SPEC, self.tick)
        self.assertEqual([o.label for o in plan.orders], ["TP1"])
        self.assertEqual(plan.orders[0].lots, 0.30)

    def test_layering_plan(self):
        signal = make_signal(entry=(1999.0, 2001.0))
        plan = build_plan(signal, decide(signal), PARAMS, SPEC, self.tick)
        self.assertEqual([(o.label, o.lots, o.kind, o.price) for o in plan.orders],
                         [("TP1-P1", 0.09, OrderKind.MARKET, None), ("TP2", 0.09, OrderKind.MARKET, None)])
        self.assertEqual([(d.label, d.lots, d.delay_s, d.take_profit, d.role) for d in plan.deferred],
                         [("TP1-P2", 0.06, 120.0, 2010.0, "TP1"), ("TP1-P3", 0.06, 240.0, 2010.0, "TP1")])
        self.assertEqual((plan.tp1_label, plan.notes), ("TP1-P1", ("Layering 3 niveaux",)))
        total = sum(o.lots for o in plan.orders) + sum(d.lots for d in plan.deferred)
        self.assertAlmostEqual(total, decide(signal).lots_total)

    def test_custom_delays_come_from_params(self):
        signal = make_signal(entry=(1999.0, 2001.0))
        params = TradingParams(layer_delay_2_s=5, layer_delay_3_s=9)
        plan = build_plan(signal, decide(signal, params), params, SPEC, self.tick)
        self.assertEqual([d.delay_s for d in plan.deferred], [5, 9])


class EngagedPlanTests(unittest.TestCase):
    tick = Tick(2000.0, 2000.0)

    def test_engaged_plan_two_targets(self):
        signal = make_signal()
        plan = build_plan(signal, decide(signal, ENGAGED), ENGAGED, SPEC, self.tick)
        self.assertEqual([(o.label, o.lots, o.take_profit, o.kind, o.price) for o in plan.orders],
                         [("TP1-P1", 0.10, 2010.0, OrderKind.MARKET, None)])
        self.assertEqual([(d.label, d.lots, d.delay_s, d.take_profit, d.role) for d in plan.deferred],
                         [("TP1-P2", 0.10, 120.0, 2010.0, "TP1"), ("TP2-P3", 0.10, 240.0, 2020.0, "TP2")])
        self.assertEqual((plan.tp1_label, plan.sniper), ("TP1-P1", True))

    def test_engaged_single_target_has_one_deferred_fraction(self):
        signal = make_signal(tps=(2010.0,))
        plan = build_plan(signal, decide(signal, ENGAGED), ENGAGED, SPEC, self.tick)
        self.assertEqual([d.label for d in plan.deferred], ["TP1-P2"])

    def test_engaged_enters_at_market_even_outside_the_zone(self):
        signal = make_signal(entry=(1900.0, 1905.0), sl=1890.0)
        plan = build_plan(signal, decide(signal, ENGAGED), ENGAGED, SPEC, self.tick)
        self.assertEqual(plan.orders[0].kind, OrderKind.MARKET)

    def test_total_engaged_exposure_respects_account_cap(self):
        signal = make_signal()
        decision = decide(signal, ENGAGED, make_account(live=True))
        plan = build_plan(signal, decision, ENGAGED, SPEC, self.tick)
        lots = sum(o.lots for o in plan.orders) + sum(d.lots for d in plan.deferred)
        self.assertAlmostEqual(lots * 1000 / 10000 * 100, 3.0)  # % du capital risqué si tout est ouvert


class SniperPriceTests(unittest.TestCase):
    def test_only_priced_market_orders_are_updated(self):
        signal = make_signal()
        plan = build_plan(signal, decide(signal), PARAMS, SPEC, Tick(2000.0, 2000.0))
        updated = with_sniper_price(plan, 2003.5)
        self.assertEqual({o.price for o in updated.orders}, {2003.5})
        layered = build_plan(make_signal(entry=(1999.0, 2001.0)), decide(make_signal(entry=(1999.0, 2001.0))),
                             PARAMS, SPEC, Tick(2000.0, 2000.0))
        self.assertEqual({o.price for o in with_sniper_price(layered, 2003.5).orders}, {None})

    def test_pending_orders_keep_their_price(self):
        signal = make_signal(entry=(1994.9, 1995.0), sl=1980.0)
        plan = build_plan(signal, decide(signal), PARAMS, SPEC, Tick(2000.0, 2000.0))
        self.assertEqual({o.price for o in with_sniper_price(plan, 2003.5).orders}, {1995.0})


class BuildRequestTests(unittest.TestCase):
    def test_prices_are_rounded_to_symbol_digits(self):
        request = build_request("XAUUSD", Side.BUY, 1989.987, OrderKind.MARKET, 0.1, 2000.12345, 2010.555,
                                PARAMS, SPEC, 777)
        self.assertEqual((request.price, request.stop_loss, request.take_profit), (2000.12, 1989.99, 2010.56))
        self.assertEqual((request.magic, request.deviation, request.comment, request.symbol), (777, 20, "TG-signal", "XAUUSD"))


if __name__ == "__main__":
    unittest.main()
