import logging
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from v2.brokers.mt5 import terminals as terminals_module
from v2.brokers.base import TerminalCheck, TerminalStatus, read_terminal_status
from v2.brokers.mt5.session import ConnectionFailed, ConnectionPolicy, Mt5Session
from v2.brokers.mt5.terminals import TerminalManager
from v2.tests.fake_mt5 import FakeMt5
from v2.tests.fakes import FakeBroker, FakeSession, make_account
from v2.tests.unit.test_mt5_adapter import BrokerTestCase
from v2.tests.unit.test_mt5_terminals import FakeInspector
from v2.tests.unit.test_mt5_worker import COLD_EXE, WARM_EXE, job, make_loop, whoami
from v2.tests.unit.test_runtime import RuntimeTestCase
from v2.ui.controllers import AppController
from v2.core.events import EventBus
from v2.tests.unit.test_ui_controllers import FakeRuntime

EXE = r"C:\inst\123\terminal64.exe"
POLICY = ConnectionPolicy(timeout_ms=30000, retries=0, retry_delay_s=0.0, cleanup_pause_s=0.0, link_wait_s=2.0)


def open_session(mt5, *, cold_start, policy=POLICY, sleeps=None):
    sleeps = [] if sleeps is None else sleeps
    ticks = iter(i * 0.5 for i in range(100000))
    return Mt5Session.open(mt5, make_account(123), EXE, policy, sleep=sleeps.append, monotonic=ticks.__next__, cold_start=cold_start)


class ColdStartSessionTests(unittest.TestCase):
    def test_cold_start_uses_the_90s_timeout_in_explicit_portable_mode(self):
        mt5 = FakeMt5()
        with self.assertLogs("v2.brokers.mt5.session", level="INFO") as logs:
            with open_session(mt5, cold_start=True):
                pass
        call = mt5.init_calls[0]
        self.assertEqual((call["timeout"], call["portable"], call["path"]), (90000, True, EXE))
        self.assertTrue(any("Premier démarrage à froid" in line and "90 s" in line for line in logs.output))

    def test_a_warm_instance_keeps_the_regular_timeout(self):
        mt5 = FakeMt5()
        with open_session(mt5, cold_start=False):
            pass
        self.assertEqual((mt5.init_calls[0]["timeout"], mt5.init_calls[0]["portable"]), (30000, True))

    def test_the_cold_timeout_never_lowers_a_longer_configured_timeout(self):
        mt5 = FakeMt5()
        with open_session(mt5, cold_start=True, policy=ConnectionPolicy(timeout_ms=90000, retries=0)):
            pass
        self.assertEqual(mt5.init_calls[0]["timeout"], 90000)

    def test_the_server_link_is_awaited_longer_after_a_cold_start(self):
        waits = {}
        for cold in (False, True):
            mt5, sleeps = FakeMt5(), []
            mt5.connected = False  # jamais relié au serveur
            with self.assertRaises(ConnectionFailed):
                open_session(mt5, cold_start=cold, sleeps=sleeps)
            waits[cold] = len(sleeps)
        self.assertGreater(waits[True], waits[False] * 5)

    def test_the_session_is_still_closed_when_the_cold_connection_fails(self):
        mt5 = FakeMt5()
        mt5.init_script = [(-10005, "IPC timeout")] * 2
        with self.assertRaises(ConnectionFailed):
            open_session(mt5, cold_start=True)
        self.assertEqual((len(mt5.init_calls), mt5.shutdown_calls), (2, 2))  # 0 retry + 1 essai de plus à froid, refermés

    def test_attempt_budget_covers_every_attempt_of_a_cold_start(self):
        policy = ConnectionPolicy(timeout_ms=30000, retries=2, retry_delay_s=3.0, link_wait_s=15.0)
        self.assertEqual(policy.attempt_budget_s(False), (30 + 15 + 3) * 3)
        self.assertEqual(policy.attempt_budget_s(True), (90 + 45 + 10) * 4)


class SessionStatusTests(unittest.TestCase):
    def test_status_reports_balance_server_and_algo_trading(self):
        mt5 = FakeMt5(equity=12345.5)
        with open_session(mt5, cold_start=False) as session:
            status = session.terminal_status()
        self.assertEqual((status.login, status.server, status.balance, status.currency, status.algo_trading, status.ping_ms),
                         (123, "FTMO-Server3", 12345.5, "USD", True, 1.5))

    def test_an_unmeasured_ping_is_not_displayed(self):
        mt5 = FakeMt5()
        with open_session(mt5, cold_start=False) as session:
            original = mt5.terminal_info
            mt5.terminal_info = lambda: type("I", (), {"connected": True, "trade_allowed": True, "ping_last": 10_000_000})()
            self.assertIsNone(session.terminal_status().ping_ms)
            mt5.terminal_info = original

    def test_algo_trading_off_is_reported(self):
        mt5 = FakeMt5()
        mt5.trade_allowed = False
        with open_session(mt5, cold_start=False) as session:
            self.assertFalse(session.terminal_status().algo_trading)

    def test_status_is_read_only(self):
        mt5 = FakeMt5()
        with open_session(mt5, cold_start=False) as session:
            session.terminal_status()
        self.assertEqual(mt5.sent, [])


class TerminalManagerColdTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.manager = TerminalManager(Path(self.tmp.name) / "inst", None, FakeInspector())

    def test_a_missing_instance_is_cold(self):
        self.assertTrue(self.manager.is_cold_start(1))

    def test_an_instance_without_accounts_dat_is_cold_and_with_it_is_warm(self):
        config = self.manager.instance_dir(1) / "config"
        config.mkdir(parents=True)
        self.assertTrue(self.manager.is_cold_start(1))
        (config / "accounts.dat").write_bytes(b"x")
        self.assertFalse(self.manager.is_cold_start(1))
        self.assertTrue(self.manager.is_cold_start(2))  # par compte


class WorkerColdStartTests(unittest.TestCase):
    def test_a_never_started_terminal_connects_with_the_long_timeout(self):
        loop, mt5, _ = make_loop(exe=COLD_EXE)
        self.assertEqual(loop.handle_job(job(whoami)).error, "")
        self.assertEqual(mt5.init_calls[0]["timeout"], 90000)

    def test_a_started_terminal_connects_with_the_regular_timeout(self):
        loop, mt5, _ = make_loop(exe=WARM_EXE)
        loop.handle_job(job(whoami))
        self.assertEqual(mt5.init_calls[0]["timeout"], 30000)

    def test_the_status_job_goes_through_the_worker_session(self):
        loop, _, _ = make_loop()
        result = loop.handle_job(job(read_terminal_status))
        self.assertEqual((result.error, result.value.login, result.value.algo_trading), ("", 123, True))


class BrokerWarmUpTests(BrokerTestCase):
    def test_warm_up_starts_the_isolated_terminal_and_reports_its_state(self):
        self.build((1,), accounts=[make_account(1, live=False, server="Demo-Server")])
        check = self.broker.warm_up_terminal(self.accounts[0])
        self.assertTrue(check.ok)
        self.assertTrue(check.cold_start)
        self.assertEqual((check.status.login, check.status.server, check.status.balance, check.status.algo_trading),
                         (1, "Demo-Server", 10000.0, True))
        self.assertTrue((self.manager.instance_dir(1) / "terminal64.exe").is_file())  # instance générée avant tout signal
        call = self.fakes[1].init_calls[0]
        self.assertEqual((call["timeout"], call["portable"]), (90000, True))
        self.assertTrue(self.manager.owns(call["path"]))
        self.assertEqual(self.fakes[1].sent, [])  # lecture seule

    def test_a_warm_instance_is_not_reported_as_cold(self):
        self.build((1,), accounts=[make_account(1, live=False)])
        self.warm(1)
        check = self.broker.warm_up_terminal(self.accounts[0])
        self.assertTrue(check.ok)
        self.assertFalse(check.cold_start)
        self.assertEqual(self.fakes[1].init_calls[0]["timeout"], 30000)

    def test_a_connection_failure_is_described_without_raising(self):
        self.build((1,), accounts=[make_account(1, live=False)])
        self.fakes[1].init_script = [(-6, "Authorization failed")]
        check = self.broker.warm_up_terminal(self.accounts[0])
        self.assertFalse(check.ok)
        self.assertIsNone(check.status)
        self.assertIn("Connexion MT5 impossible", check.error)

    def test_a_missing_template_terminal_is_reported(self):
        self.build((1,), with_template=False, accounts=[make_account(1, live=False)])
        with mock.patch.object(terminals_module, "TEMPLATE_TERMINAL", Path(self.tmp.name) / "nowhere.exe"):
            check = self.broker.warm_up_terminal(self.accounts[0])
        self.assertFalse(check.ok)
        self.assertIn("modèle", check.error)

    def test_the_session_is_not_kept_open_by_a_test(self):
        self.build((1,), accounts=[make_account(1, live=False)], idle_grace_s=0.0)
        self.broker.warm_up_terminal(self.accounts[0])
        deadline = time.monotonic() + 5
        while self.fakes[1].initialized and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(self.fakes[1].initialized)  # fermée dès le délai d'inactivité : silence au repos

    def test_task_timeout_is_extended_only_for_cold_instances(self):
        self.build((1, 2), job_timeout_s=30.0)
        self.warm(2)
        cold, warm = self.accounts[0], self.accounts[1]
        self.assertEqual(self.broker._job_timeout_for([warm]), 30.0)
        self.assertGreaterEqual(self.broker._job_timeout_for([cold]), POLICY.attempt_budget_s(True) + 30.0 - 1e-9)
        self.assertGreaterEqual(self.broker._job_timeout_for([cold, warm]), self.broker._job_timeout_for([cold]))

    def test_the_regular_connection_of_a_never_started_instance_also_uses_the_long_timeout(self):
        self.build((1,), accounts=[make_account(1, live=False)])
        self.broker.run(whoami, [(self.accounts[0], None)])
        self.assertEqual(self.fakes[1].init_calls[0]["timeout"], 90000)

    def test_a_direct_session_follows_the_same_rule(self):
        self.build((1,), accounts=[make_account(1, live=False)])
        with self.broker.session(self.accounts[0]):
            pass
        self.assertEqual(self.fakes[1].init_calls[0]["timeout"], 90000)


class DefaultBrokerWarmUpTests(unittest.TestCase):
    def test_the_generic_implementation_works_with_any_broker(self):
        account = make_account(1, live=False)
        broker = FakeBroker([FakeSession(account)])
        check = broker.warm_up_terminal(account)
        self.assertEqual((check.ok, check.cold_start, check.status.login), (True, False, 1))

    def test_an_unreadable_status_is_a_failure(self):
        account = make_account(1, live=False)
        session = FakeSession(account)
        session.status = None
        check = FakeBroker([session]).warm_up_terminal(account)
        self.assertFalse(check.ok)
        self.assertIn("illisible", check.error)

    def test_a_worker_failure_is_reported(self):
        account = make_account(1, live=False)
        broker = FakeBroker([FakeSession(account)])
        broker.fail_logins.add(1)
        check = broker.warm_up_terminal(account)
        self.assertEqual((check.ok, check.error), (False, "worker en échec"))


class RuntimeTestMt5Tests(RuntimeTestCase):
    def check(self, login=1):
        with self.assertLogs("v2.runtime", level="DEBUG") as logs:
            result = self.runtime.warm_up_terminal(login)
        return result, "\n".join(logs.output)

    def test_balance_server_and_algo_trading_are_logged(self):
        account = make_account(1, live=True, name="FTMO", server="FTMO-Server2")
        self.build([account])
        result, text = self.check()
        self.assertTrue(result.ok)
        self.assertIn("[TEST MT5] FTMO [LIVE] #1", text)
        self.assertIn("serveur FTMO-Server2", text)
        self.assertIn("solde 10000.00 USD", text)
        self.assertIn("Algo Trading ACTIVÉ", text)
        self.assertNotIn("WARNING", text)

    def test_disabled_algo_trading_raises_a_warning(self):
        account = make_account(1, live=False)
        self.build([account])
        self.broker.sessions[1].status = TerminalStatus(1, "S", 5.0, 5.0, "EUR", False)
        _, text = self.check()
        self.assertIn("Algo Trading DÉSACTIVÉ", text)
        self.assertIn("WARNING", text)
        self.assertIn("10027", text)

    def test_a_cold_start_is_mentioned(self):
        self.build([make_account(1, live=False)])
        self.broker.is_cold_start = lambda account: True  # type: ignore[assignment]
        _, text = self.check()
        self.assertIn("premier démarrage à froid", text)

    def test_a_failure_is_an_error_log(self):
        self.build([make_account(1, live=False)])
        self.broker.fail_logins.add(1)
        result, text = self.check()
        self.assertFalse(result.ok)
        self.assertIn("ERROR", text)
        self.assertIn("ÉCHEC - worker en échec", text)

    def test_unknown_account(self):
        self.build([])
        result, text = self.check(99)
        self.assertEqual((result.ok, result.error), (False, "compte introuvable"))
        self.assertIn("introuvable", text)

    def test_a_disabled_account_can_be_tested(self):
        self.build([make_account(1, live=False, enabled=False)])
        self.assertTrue(self.check()[0].ok)

    def test_the_test_never_places_an_order_nor_holds_a_session(self):
        self.build([make_account(1, live=True)])
        self.check()
        self.assertEqual(self.broker.sessions[1].sent, [])
        self.assertTrue(all(not held for held in self.broker.holds))


class ControllerTestTerminalTests(unittest.TestCase):
    def setUp(self):
        self.runtime = FakeRuntime()
        self.controller = AppController(self.runtime, EventBus())

    def wait(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.01)
        return predicate()

    def test_the_test_runs_in_the_background_without_blocking_the_caller(self):
        self.runtime.test_gate = gate = threading.Event()
        begin = time.monotonic()
        self.assertTrue(self.controller.test_terminal(7))
        self.assertLess(time.monotonic() - begin, 0.5)
        self.assertTrue(self.wait(lambda: "test:7" in self.runtime.calls))
        self.assertEqual(self.controller.testing(), frozenset({7}))
        gate.set()
        self.assertTrue(self.wait(lambda: not self.controller.testing()))

    def test_a_second_click_on_the_same_account_is_ignored_while_running(self):
        self.runtime.test_gate = gate = threading.Event()
        self.assertTrue(self.controller.test_terminal(7))
        self.assertFalse(self.controller.test_terminal(7))
        self.assertTrue(self.controller.test_terminal(8))  # un autre compte reste testable en parallèle
        gate.set()
        self.assertTrue(self.wait(lambda: not self.controller.testing()))
        self.assertEqual(sorted(c for c in self.runtime.calls if c.startswith("test:")), ["test:7", "test:8"])

    def test_an_exception_is_logged_and_the_account_is_released(self):
        self.runtime.test_error = RuntimeError("boom")
        with self.assertLogs("v2.ui.controllers", level=logging.ERROR):
            self.controller.test_terminal(7)
            self.assertTrue(self.wait(lambda: not self.controller.testing()))
        self.runtime.test_error = None
        self.assertTrue(self.controller.test_terminal(7))
        self.wait(lambda: not self.controller.testing())


class CheckModelTests(unittest.TestCase):
    def test_defaults(self):
        check = TerminalCheck(1, False)
        self.assertEqual((check.cold_start, check.status, check.error), (False, None, ""))


if __name__ == "__main__":
    unittest.main()
