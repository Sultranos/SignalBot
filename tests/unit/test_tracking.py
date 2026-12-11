import unittest

from v2.core import tracking
from v2.core.models import DeferredFraction, Side, TradingParams
from v2.core.tracking import CancelOrders, CloseTrade, MoveStop, OpenFraction, TradeView, evaluate
from v2.tests.fakes import make_trade

PARAMS = TradingParams()  # retracement 20 points = 0.20 avec point 0.01
NOW = 1000.0


def view(bid=2000.0, ask=2000.0, tp1=True, tp2=True, point=0.01):
    return TradeView(tp1, tp2, bid, ask, point)


def fraction(label="TP1-P2", due=NOW - 1, tp=2010.0, role="TP1", lots=0.1, retries=0):
    return DeferredFraction(label, lots, due, tp, role, retries)


class SafeZoneBuyTests(unittest.TestCase):
    def test_below_trigger_nothing_happens(self):
        decision = evaluate(make_trade(), view(bid=2005.0), NOW, PARAMS)
        self.assertEqual((decision.actions, decision.finalize, decision.notes), ((), False, ()))
        self.assertFalse(decision.trade.safe_zone_active)

    def test_reaching_trigger_activates_zone_with_peak(self):
        decision = evaluate(make_trade(), view(bid=2007.5), NOW, PARAMS)
        self.assertTrue(decision.trade.safe_zone_active)
        self.assertEqual(decision.trade.peak_price, 2007.5)
        self.assertEqual(decision.actions, ())
        self.assertIn("Zone Sûre activée", decision.notes[0])

    def test_peak_follows_price_up(self):
        trade = make_trade(safe_zone_active=True, peak_price=2007.5)
        decision = evaluate(trade, view(bid=2008.0), NOW, PARAMS)
        self.assertEqual(decision.trade.peak_price, 2008.0)
        self.assertEqual(decision.actions, ())

    def test_small_retracement_is_tolerated(self):
        trade = make_trade(safe_zone_active=True, peak_price=2008.0)
        decision = evaluate(trade, view(bid=2007.9), NOW, PARAMS)
        self.assertEqual((decision.actions, decision.finalize), ((), False))

    def test_big_retracement_closes_everything(self):
        trade = make_trade(safe_zone_active=True, peak_price=2008.0, pending_tickets=(9, 10))
        decision = evaluate(trade, view(bid=2007.0), NOW, PARAMS)
        close = decision.actions[0]
        self.assertIsInstance(close, CloseTrade)
        self.assertEqual((close.tickets, close.cancel_orders), ((1, 2, 9, 10), (9, 10)))
        self.assertTrue(decision.finalize)

    def test_exit_price_is_the_bid_for_a_buy(self):
        trade = make_trade(safe_zone_active=True, peak_price=2008.0)
        decision = evaluate(trade, view(bid=2007.0, ask=2009.0), NOW, PARAMS)  # l'ask n'entre pas en jeu
        self.assertIsInstance(decision.actions[0], CloseTrade)

    def test_missing_second_ticket_is_not_closed(self):
        trade = make_trade(ticket_tp2=0, safe_zone_active=True, peak_price=2008.0)
        close = evaluate(trade, view(bid=2007.0, tp2=False), NOW, PARAMS).actions[0]
        self.assertEqual(close.tickets, (1,))

    def test_default_trigger_computed_when_missing(self):
        decision = evaluate(make_trade(safe_zone_trigger=0.0), view(bid=2007.5), NOW, PARAMS)
        self.assertTrue(decision.trade.safe_zone_active)


class SafeZoneSellTests(unittest.TestCase):
    def sell(self, **kw):
        base = dict(side=Side.SELL, tp1_price=1990.0, stop_loss=2010.0, safe_zone_trigger=1992.5)
        base.update(kw)
        return make_trade(**base)

    def test_activation_uses_the_ask(self):
        self.assertFalse(evaluate(self.sell(), view(bid=1990.0, ask=1995.0), NOW, PARAMS).trade.safe_zone_active)
        self.assertTrue(evaluate(self.sell(), view(bid=1990.0, ask=1992.5), NOW, PARAMS).trade.safe_zone_active)

    def test_retracement_up_closes(self):
        trade = self.sell(safe_zone_active=True, peak_price=1992.0)
        self.assertEqual(evaluate(trade, view(ask=1992.1), NOW, PARAMS).actions, ())
        self.assertIsInstance(evaluate(trade, view(ask=1993.0), NOW, PARAMS).actions[0], CloseTrade)

    def test_peak_follows_price_down(self):
        trade = self.sell(safe_zone_active=True, peak_price=1992.0)
        self.assertEqual(evaluate(trade, view(ask=1991.0), NOW, PARAMS).trade.peak_price, 1991.0)


class Tp1ClosedTests(unittest.TestCase):
    def test_tp2_goes_to_break_even_and_tracking_ends(self):
        trade = make_trade(deferred=(fraction(due=NOW + 100),), pending_tickets=(9,))
        decision = evaluate(trade, view(tp1=False, tp2=True), NOW, PARAMS)
        self.assertEqual(decision.actions, (CancelOrders((9,)), MoveStop(2, 2000.1)))  # offset par défaut : 1 pip = 0.1
        self.assertEqual(decision.trade.deferred, ())
        self.assertTrue(decision.finalize)
        self.assertIn("fractions différées annulées", decision.notes[0])

    def test_nothing_to_do_when_everything_is_closed(self):
        decision = evaluate(make_trade(), view(tp1=False, tp2=False), NOW, PARAMS)
        self.assertEqual((decision.actions, decision.finalize, decision.notes), ((), True, ()))

    def test_no_stop_move_without_second_ticket(self):
        decision = evaluate(make_trade(ticket_tp2=0), view(tp1=False, tp2=False), NOW, PARAMS)
        self.assertEqual(decision.actions, ())


class UnavailableDataTests(unittest.TestCase):
    def test_unknown_positions_defer_the_cycle(self):
        for tp1, tp2 in ((None, True), (True, None)):
            decision = evaluate(make_trade(), view(tp1=tp1, tp2=tp2), NOW, PARAMS)
            self.assertEqual((decision.actions, decision.finalize), ((), False))
            self.assertIn("positions_get", decision.notes[0])

    def test_missing_tick_defers_the_cycle(self):
        decision = evaluate(make_trade(), TradeView(True, True, None, None, 0.01), NOW, PARAMS)
        self.assertEqual((decision.actions, decision.finalize), ((), False))


class DeferredFractionTests(unittest.TestCase):
    def test_better_price_opens_the_fraction(self):
        trade = make_trade(deferred=(fraction(),))
        decision = evaluate(trade, view(bid=1998.0, ask=1998.0), NOW, PARAMS)  # BUY : ask < première fraction
        self.assertEqual(decision.actions, (OpenFraction(fraction()),))
        self.assertEqual(len(decision.trade.deferred), 1)  # reste suivie jusqu'à confirmation

    def test_not_due_fraction_is_left_alone(self):
        trade = make_trade(deferred=(fraction(due=NOW + 60),))
        decision = evaluate(trade, view(ask=1998.0), NOW, PARAMS)
        self.assertEqual((decision.actions, decision.trade.deferred), ((), trade.deferred))

    def test_not_better_price_cancels_it(self):
        trade = make_trade(deferred=(fraction(),))
        decision = evaluate(trade, view(bid=2001.0, ask=2001.0), NOW, PARAMS)
        self.assertEqual((decision.actions, decision.trade.deferred), ((), ()))
        self.assertIn("annulée", decision.notes[0])

    def test_safe_zone_cancels_due_fractions(self):
        trade = make_trade(deferred=(fraction(),), safe_zone_active=True, peak_price=2005.0)
        decision = evaluate(trade, view(bid=2005.0, ask=1998.0), NOW, PARAMS)
        self.assertEqual((decision.actions, decision.trade.deferred), ((), ()))

    def test_price_beyond_tp_or_sl_cancels(self):
        for ask in (2010.5, 1989.0):  # TP1 atteint / stop dépassé (seuil de zone sûre écarté pour isoler le cas)
            trade = make_trade(deferred=(fraction(),), safe_zone_trigger=3000.0)
            decision = evaluate(trade, view(bid=ask, ask=ask), NOW, PARAMS)
            self.assertEqual(decision.trade.deferred, (), ask)

    def test_due_fractions_are_processed_in_order(self):
        a, b = fraction("A", due=NOW - 5), fraction("B", due=NOW - 10)
        decision = evaluate(make_trade(deferred=(a, b)), view(ask=1998.0), NOW, PARAMS)
        self.assertEqual([x.fraction.label for x in decision.actions], ["B", "A"])

    def test_sell_fraction_needs_a_higher_price(self):
        trade = make_trade(side=Side.SELL, tp1_price=1990.0, stop_loss=2010.0, safe_zone_trigger=1992.5,
                           deferred=(fraction(tp=1990.0),))
        better = evaluate(trade, view(bid=2002.0, ask=2002.0), NOW, PARAMS)
        self.assertEqual(len(better.actions), 1)
        worse = evaluate(trade, view(bid=1999.0, ask=1999.0), NOW, PARAMS)
        self.assertEqual(worse.actions, ())

    def test_safe_zone_activation_postpones_fractions_to_next_cycle(self):
        trade = make_trade(deferred=(fraction(),))
        decision = evaluate(trade, view(bid=2007.5, ask=1998.0), NOW, PARAMS)
        self.assertTrue(decision.trade.safe_zone_active)
        self.assertEqual((decision.actions, len(decision.trade.deferred)), ((), 1))


class ApplyFractionResultTests(unittest.TestCase):
    def test_success_records_ticket_and_removes_fraction(self):
        trade = make_trade(deferred=(fraction("A"), fraction("B")), pending_tickets=(9,))
        updated, message = tracking.apply_fraction_result(trade, fraction("A"), ticket=55)
        self.assertEqual((updated.pending_tickets, [f.label for f in updated.deferred], updated.ticket_tp2), ((9, 55), ["B"], 2))
        self.assertIn("#55", message)

    def test_tp2_fraction_becomes_ticket_tp2(self):
        trade = make_trade(ticket_tp2=0, deferred=(fraction("TP2-P3", role="TP2"),))
        updated, _ = tracking.apply_fraction_result(trade, fraction("TP2-P3", role="TP2"), ticket=77)
        self.assertEqual((updated.ticket_tp2, updated.deferred), (77, ()))

    def test_margin_error_cancels_all_fractions(self):
        trade = make_trade(deferred=(fraction("A"), fraction("B")))
        updated, message = tracking.apply_fraction_result(trade, fraction("A"), margin_error=True)
        self.assertEqual(updated.deferred, ())
        self.assertIn("Marge insuffisante", message)

    def test_failure_is_retried_then_abandoned(self):
        trade = make_trade(deferred=(fraction(),))
        once, _ = tracking.apply_fraction_result(trade, fraction(), max_retries=3)
        self.assertEqual(once.deferred[0].retries, 1)
        twice, _ = tracking.apply_fraction_result(once, once.deferred[0], max_retries=3)
        self.assertEqual(twice.deferred[0].retries, 2)
        last, message = tracking.apply_fraction_result(twice, twice.deferred[0], max_retries=3)
        self.assertEqual(last.deferred, ())
        self.assertIn("abandonnée", message)

    def test_other_fractions_are_preserved_on_failure(self):
        trade = make_trade(deferred=(fraction("A"), fraction("B")))
        updated, _ = tracking.apply_fraction_result(trade, fraction("A"), max_retries=3)
        self.assertEqual({f.label for f in updated.deferred}, {"A", "B"})


if __name__ == "__main__":
    unittest.main()
