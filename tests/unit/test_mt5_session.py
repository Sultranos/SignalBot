import logging
import unittest

from v2.brokers.mt5.session import (
    ConnectionFailed, ConnectionPolicy, Mt5Session, format_error, validate_credentials,
)
from v2.core.models import OrderKind, OrderRequest, Side
from v2.tests.fake_mt5 import FakeMt5
from v2.tests.fakes import make_account

EXE = r"C:\inst\123\terminal64.exe"
POLICY = ConnectionPolicy(timeout_ms=30000, retries=2, retry_delay_s=3.0, cleanup_pause_s=2.0, link_wait_s=2.0)


def open_session(mt5, account=None, **kw):
    sleeps = kw.setdefault("sleeps", [])
    return Mt5Session.open(mt5, account or make_account(123), EXE, POLICY, sleep=sleeps.append,
                           monotonic=kw.get("monotonic", iter(i * 0.5 for i in range(1000)).__next__),
                           on_ipc_error=kw.get("on_ipc_error"))


def request(kind=OrderKind.MARKET, side=Side.BUY, price=2000.0):
    return OrderRequest("XAUUSD", side, kind, 0.1, price, 1990.0, 2010.0, 20, 777, "TG-signal")


class ValidationTests(unittest.TestCase):
    def test_valid_account(self):
        self.assertEqual(validate_credentials(make_account(1)), [])

    def test_invalid_accounts(self):
        self.assertIn("mot de passe", " ".join(validate_credentials(make_account(1, password=""))))
        self.assertIn("serveur", " ".join(validate_credentials(make_account(1, server=" FTMO-Server "))))

    def test_invalid_credentials_never_reach_mt5(self):
        mt5 = FakeMt5()
        with self.assertRaises(ConnectionFailed):
            open_session(mt5, make_account(1, password=""))
        self.assertEqual(mt5.init_calls, [])


class ConnectionTests(unittest.TestCase):
    def test_connects_the_isolated_instance_in_portable_mode(self):
        mt5 = FakeMt5()
        with open_session(mt5) as session:
            self.assertTrue(session.is_alive())
        call = mt5.init_calls[0]
        self.assertEqual((call["path"], call["portable"], call["login"], call["server"], call["timeout"]),
                         (EXE, True, 123, "FTMO-Server3", 30000))
        self.assertIsInstance(call["login"], int)
        self.assertEqual(mt5.shutdown_calls, 1)

    def test_the_standard_terminal_is_connected_in_normal_mode(self):
        mt5 = FakeMt5()
        standard = r"C:\Program Files\MetaTrader 5\terminal64.exe"
        Mt5Session.open(mt5, make_account(123), standard, POLICY, sleep=lambda _s: None, portable=False).close()
        call = mt5.init_calls[0]
        self.assertEqual((call["path"], call["portable"], call["login"], call["server"]),
                         (standard, False, 123, "FTMO-Server3"))

    def test_portable_is_the_default_for_isolated_instances(self):
        mt5 = FakeMt5()
        open_session(mt5).close()
        self.assertIs(mt5.init_calls[0]["portable"], True)

    def test_session_closes_even_when_the_block_raises(self):
        mt5 = FakeMt5()
        with self.assertRaises(RuntimeError):
            with open_session(mt5):
                raise RuntimeError("boom")
        self.assertEqual(mt5.shutdown_calls, 1)

    def test_close_is_idempotent_and_marks_the_session_dead(self):
        mt5 = FakeMt5()
        session = open_session(mt5)
        session.close()
        session.close()
        self.assertEqual(mt5.shutdown_calls, 1)
        self.assertFalse(session.is_alive())

    def test_ipc_timeout_is_retried_with_a_pause(self):
        mt5, sleeps = FakeMt5(), []
        mt5.init_script = [(-10005, "IPC timeout"), True]
        open_session(mt5, sleeps=sleeps).close()
        self.assertEqual((len(mt5.init_calls), sleeps), (2, [3.0]))

    def test_every_ipc_code_is_retried(self):
        for code in (-10001, -10004, -10005):
            mt5 = FakeMt5()
            mt5.init_script = [(code, "ipc"), True]
            open_session(mt5).close()
            self.assertEqual(len(mt5.init_calls), 2, code)

    def test_first_ipc_error_waits_for_the_starting_terminal_and_never_kills_it(self):
        mt5, sleeps, hook = FakeMt5(), [], []
        mt5.init_script = [(-10001, "IPC")]
        open_session(mt5, sleeps=sleeps, on_ipc_error=lambda: hook.append(1) or True).close()
        self.assertEqual((hook, sleeps, len(mt5.init_calls)), ([], [3.0], 2))  # attente puis nouvel essai, sans fermeture

    def test_second_consecutive_ipc_error_closes_the_stuck_terminal_with_a_clear_log(self):
        mt5, sleeps, hook = FakeMt5(), [], []
        mt5.init_script = [(-10001, "IPC"), (-10005, "IPC")]
        with self.assertLogs("v2.brokers.mt5.session", level=logging.WARNING) as logs:
            open_session(mt5, sleeps=sleeps, on_ipc_error=lambda: hook.append(1) or True).close()
        self.assertEqual((hook, sleeps), ([1], [3.0, 2.0]))
        self.assertTrue(any("[Nettoyage IPC] Fermeture du processus MT5 résiduel avant nouvelle tentative..." in m for m in logs.output))

    def test_nothing_to_clean_means_the_normal_retry_delay(self):
        mt5, sleeps = FakeMt5(), []
        mt5.init_script = [(-10005, "IPC"), (-10005, "IPC")]
        open_session(mt5, sleeps=sleeps, on_ipc_error=lambda: False).close()
        self.assertEqual(sleeps, [3.0, 3.0])

    def test_a_non_ipc_error_between_ipc_errors_does_not_count_as_stuck(self):
        mt5, hook = FakeMt5(), []
        mt5.init_script = [(-10005, "IPC"), True]
        open_session(mt5, on_ipc_error=lambda: hook.append(1) or True).close()
        self.assertEqual(hook, [])

    def test_retries_are_bounded(self):
        mt5 = FakeMt5()
        mt5.init_script = [(-10005, "IPC")] * 5
        with self.assertRaises(ConnectionFailed) as ctx:
            open_session(mt5)
        self.assertEqual((len(mt5.init_calls), ctx.exception.code, mt5.shutdown_calls), (3, -10005, 3))

    def test_authentication_error_is_not_retried(self):
        mt5 = FakeMt5()
        mt5.init_script = [(-6, "Authorization failed"), True]
        with self.assertRaises(ConnectionFailed) as ctx:
            open_session(mt5)
        self.assertEqual((len(mt5.init_calls), ctx.exception.code), (1, -6))
        self.assertIn("authentification", str(ctx.exception))

    def test_terminal_opened_on_another_account_is_refused_and_closed(self):
        mt5 = FakeMt5(login=999)
        with self.assertRaises(ConnectionFailed) as ctx:
            open_session(mt5)
        self.assertIn("autre compte", str(ctx.exception))
        self.assertEqual(mt5.shutdown_calls, 1)

    def test_terminal_that_never_reaches_the_server_is_refused(self):
        mt5 = FakeMt5()
        mt5.connected = False
        with self.assertRaises(ConnectionFailed) as ctx:
            open_session(mt5)
        self.assertIn("non relié", str(ctx.exception))
        self.assertEqual(mt5.shutdown_calls, 1)

    def test_session_detects_a_lost_connection(self):
        mt5 = FakeMt5()
        session = open_session(mt5)
        mt5.connected = False
        self.assertFalse(session.is_alive())

    def test_error_formatting_includes_a_hint(self):
        mt5 = FakeMt5()
        mt5._error = (-10005, "IPC timeout")
        self.assertIn("n'a pas répondu à temps", format_error(mt5))


class QueryTests(unittest.TestCase):
    def setUp(self):
        self.mt5 = FakeMt5()
        self.session = open_session(self.mt5)
        self.addCleanup(self.session.close)

    def test_account_state_reads_the_server_date_from_the_tick(self):
        state = self.session.account_state("XAUUSD")
        self.assertEqual((state.equity, state.currency, state.server_date), (10000.0, "USD", "2026-11-14"))

    def test_closed_market_falls_back_to_the_last_m1_bar(self):
        self.mt5.frozen_symbols = {"XAUUSD"}
        self.assertEqual(self.session.account_state("XAUUSD").server_date, "2026-11-14")

    def test_unknown_symbol_falls_back_to_the_reference_symbol(self):
        self.assertEqual(self.session.account_state("NOPE").server_date, "2026-11-14")

    def test_no_server_date_available(self):
        self.mt5.symbols.clear()
        self.mt5.quotes.clear()
        self.assertEqual(self.session.account_state("XAUUSD").server_date, "")

    def test_symbol_spec_and_tick(self):
        spec = self.session.symbol_spec("XAUUSD")
        self.assertEqual((spec.volume_min, spec.volume_step, spec.point, spec.digits), (0.01, 0.01, 0.01, 2))
        tick = self.session.tick("XAUUSD")
        self.assertEqual((tick.bid, tick.ask), (2000.0, 2000.2))
        self.assertIsNone(self.session.symbol_spec("NOPE"))
        self.assertIsNone(self.session.tick("NOPE"))

    def test_loss_per_lot_is_positive_and_none_when_not_a_loss(self):
        self.assertAlmostEqual(self.session.loss_per_lot(Side.BUY, "XAUUSD", 2000.0, 1990.0), 1000.0)
        self.assertAlmostEqual(self.session.loss_per_lot(Side.SELL, "XAUUSD", 2000.0, 2010.0), 1000.0)
        self.assertIsNone(self.session.loss_per_lot(Side.BUY, "XAUUSD", 2000.0, 2010.0))

    def test_positions_and_orders_are_mapped(self):
        self.session.send(request())
        self.session.send(request(OrderKind.LIMIT, Side.SELL, 2010.0))
        positions = self.session.open_positions()
        self.assertEqual([(p.symbol, p.side, p.lots, p.stop_loss, p.take_profit, p.magic) for p in positions],
                         [("XAUUSD", Side.BUY, 0.1, 1990.0, 2010.0, 777)])
        self.assertEqual(len(self.session.open_positions("XAUUSD")), 1)
        self.assertEqual(self.session.open_positions("EURUSD"), [])
        self.assertEqual([(o.symbol, o.magic) for o in self.session.pending_orders()], [("XAUUSD", 777)])
        self.assertTrue(self.session.is_position_open(positions[0].ticket))
        self.assertFalse(self.session.is_position_open(1))

    def test_unreadable_positions_are_none(self):
        self.mt5.positions_error = True
        self.assertIsNone(self.session.is_position_open(1))
        self.assertIsNone(self.session.open_positions())


class OrderTests(unittest.TestCase):
    def setUp(self):
        self.mt5 = FakeMt5()
        self.session = open_session(self.mt5, make_account(123))
        self.addCleanup(self.session.close)

    def test_market_order_payload_and_result(self):
        result = self.session.send(request())
        self.assertTrue(result.ok)
        self.assertEqual((result.ticket, result.price, result.retcode), (5000, 2000.0, 10009))
        sent = self.mt5.sent[0]
        self.assertEqual((sent["action"], sent["type"], sent["volume"], sent["price"], sent["sl"], sent["tp"]),
                         (1, 0, 0.1, 2000.0, 1990.0, 2010.0))
        self.assertEqual((sent["deviation"], sent["magic"], sent["comment"], sent["type_filling"]), (20, 777, "TG-signal", 0))

    def test_sell_and_pending_order_types(self):
        for side, kind, expected in ((Side.SELL, OrderKind.MARKET, 1), (Side.BUY, OrderKind.LIMIT, 2),
                                     (Side.SELL, OrderKind.LIMIT, 3), (Side.BUY, OrderKind.STOP, 4), (Side.SELL, OrderKind.STOP, 5)):
            self.session.send(request(kind, side))
            self.assertEqual(self.mt5.sent[-1]["type"], expected, (side, kind))
        self.assertEqual(self.mt5.sent[-1]["action"], 5)
        self.assertEqual(self.mt5.sent[-1]["type_filling"], 2)  # RETURN pour les ordres en attente

    def test_unknown_symbol(self):
        result = self.session.send(OrderRequest("NOPE", Side.BUY, OrderKind.MARKET, 0.1, 1, 0.5, 2, 20, 1))
        self.assertFalse(result.ok)

    def test_no_money_is_flagged_and_never_retried(self):
        self.mt5.retcode_script = [10019, 10009]
        result = self.session.send(request())
        self.assertFalse(result.ok)
        self.assertTrue(result.margin_error)
        self.assertEqual((result.retcode, len(self.mt5.sent)), (10019, 1))

    def test_requote_is_retried_with_a_fresh_price(self):
        self.mt5.retcode_script = [10004]
        self.mt5.quotes["XAUUSD"] = (2000.0, 2000.2)
        result = self.session.send(request(price=1999.0))
        self.assertTrue(result.ok)
        self.assertEqual([s["price"] for s in self.mt5.sent], [1999.0, 2000.2])

    def test_requotes_are_bounded(self):
        self.mt5.retcode_script = [10004] * 10
        result = self.session.send(request())
        self.assertEqual((result.ok, len(self.mt5.sent)), (False, 4))

    def test_other_rejections_are_reported_with_their_retcode(self):
        self.mt5.retcode_script = [10016]
        result = self.session.send(request())
        self.assertEqual((result.ok, result.retcode, result.margin_error), (False, 10016, False))
        self.assertIn("10016", result.message)

    def test_no_response_from_the_broker(self):
        self.mt5.order_send = lambda payload: None  # type: ignore[assignment]
        result = self.session.send(request())
        self.assertFalse(result.ok)
        self.assertIn("sans réponse", result.message)

    def test_close_position_places_the_opposite_deal(self):
        ticket = self.session.send(request()).ticket
        self.assertTrue(self.session.close_position(ticket).ok)
        closing = self.mt5.sent[-1]
        self.assertEqual((closing["type"], closing["price"], closing["position"], closing["magic"], closing["deviation"]),
                         (1, 2000.0, ticket, 123456, 20))
        self.assertFalse(self.session.is_position_open(ticket))

    def test_closing_an_absent_position_is_a_success(self):
        self.assertTrue(self.session.close_position(42).ok)
        self.assertEqual(self.mt5.sent, [])

    def test_cancel_order(self):
        ticket = self.session.send(request(OrderKind.LIMIT)).ticket
        self.assertTrue(self.session.cancel_order(ticket).ok)
        self.assertEqual(self.mt5.orders, {})
        self.assertTrue(self.session.cancel_order(ticket).ok)  # déjà absent

    def test_modify_stop_keeps_the_take_profit_and_tolerates_no_change(self):
        ticket = self.session.send(request()).ticket
        self.assertTrue(self.session.modify_stop(ticket, 1995.0).ok)
        self.assertEqual((self.mt5.sent[-1]["sl"], self.mt5.sent[-1]["tp"]), (1995.0, 2010.0))
        again = self.session.modify_stop(ticket, 1995.0)  # MT5 répond 10025 : aucun changement
        self.assertTrue(again.ok)
        self.assertEqual(again.retcode, 10025)
        self.assertTrue(self.session.modify_stop(999, 1.0).ok)  # position absente

    def test_abort_flag_is_exposed(self):
        flag = {"v": False}
        session = Mt5Session.open(FakeMt5(), make_account(1), EXE, POLICY, aborted=lambda: flag["v"],
                                  sleep=lambda s: None, monotonic=iter(i * 0.5 for i in range(1000)).__next__)
        self.assertFalse(session.aborted)
        flag["v"] = True
        self.assertTrue(session.aborted)
        session.close()


if __name__ == "__main__":
    unittest.main()
