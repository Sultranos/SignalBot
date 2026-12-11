import threading
import unittest
from pathlib import Path

from v2.brokers.mt5.terminals import TerminalProcess
from v2.tests.fakes import make_account
from v2.tests.unit.test_mt5_adapter import BrokerTestCase


class HybridTerminalTests(BrokerTestCase):
    """Terminal standard (mode normal) pour le 1er compte actif, instances portables isolées pour les suivants."""

    def assert_standard(self, login):
        call = self.fakes[login].init_calls[0]
        self.assertFalse(call["portable"])
        self.assertEqual(Path(call["path"]), self.template)
        self.assertFalse(self.manager.owns(call["path"]))

    def assert_isolated(self, login):
        call = self.fakes[login].init_calls[0]
        self.assertTrue(call["portable"])
        self.assertTrue(self.manager.owns(call["path"]))
        self.assertEqual(Path(call["path"]).parent.name, str(login))

    def test_a_single_active_account_uses_the_standard_terminal_in_normal_mode(self):
        self.build((1,), accounts=[make_account(1)], hybrid=True)
        self.broker.prepare(self.accounts)
        self.broker.run(lambda s, p: None, [(self.accounts[0], None)])
        self.assert_standard(1)
        self.assertFalse(self.manager.instance_dir(1).exists())  # rien cloné : les serveurs FTMO restent ceux d'AppData

    def test_the_first_active_account_gets_the_standard_terminal_the_others_isolated_instances(self):
        self.build((1, 2, 3), accounts=[make_account(1), make_account(2), make_account(3)], hybrid=True)
        self.broker.prepare(self.accounts)
        self.broker.run(lambda s, p: None, [(a, None) for a in self.accounts])
        self.assert_standard(1)
        self.assert_isolated(2)
        self.assert_isolated(3)
        self.assertFalse(self.manager.instance_dir(1).exists())

    def test_disabled_accounts_do_not_count_as_active(self):
        accounts = [make_account(1, enabled=False), make_account(2), make_account(3, enabled=False)]
        self.build((1, 2, 3), accounts=accounts, hybrid=True)
        self.broker.prepare(self.accounts)
        self.broker.run(lambda s, p: None, [(self.accounts[1], None)])
        self.assert_standard(2)

    def test_a_standalone_test_uses_the_standard_terminal_when_nothing_else_is_running(self):
        self.build((1, 2), hybrid=True)
        check = self.broker.warm_up_terminal(self.accounts[1])
        self.assertTrue(check.ok)
        self.assertFalse(check.cold_start)  # terminal standard : jamais un démarrage à froid d'instance
        self.assert_standard(2)
        self.assertEqual(self.fakes[2].init_calls[0]["timeout"], 30000)

    def test_a_standalone_test_uses_an_isolated_instance_when_the_standard_terminal_is_busy(self):
        self.build((1, 2), hybrid=True)
        self.broker.prepare(self.accounts)
        self.broker.run(lambda s, p: None, [(self.accounts[0], None)])
        check = self.broker.warm_up_terminal(self.accounts[1])
        self.assertTrue(check.ok)
        self.assert_standard(1)
        self.assert_isolated(2)

    def test_prepare_hands_the_standard_terminal_back_to_the_first_active_account(self):
        self.build((1, 2), hybrid=True)
        self.broker.run(lambda s, p: None, [(self.accounts[1], None)])  # TEST isolé sur le compte 2 : prend le standard
        self.assert_standard(2)
        self.broker.prepare(self.accounts)
        self.broker.run(lambda s, p: None, [(a, None) for a in self.accounts])
        self.assertEqual(self.manager.standard_owner, 1)
        self.assertFalse(self.fakes[1].init_calls[-1]["portable"])
        self.assertTrue(self.fakes[2].init_calls[-1]["portable"])

    def test_a_tracked_standard_owner_keeps_the_terminal_on_prepare(self):
        self.build((1, 2), hybrid=True)
        self.broker.run(lambda s, p: None, [(self.accounts[1], None)])
        self.broker.hold_sessions({2})
        self.broker.prepare(self.accounts)
        self.assertEqual(self.manager.standard_owner, 2)
        self.broker.run(lambda s, p: None, [(self.accounts[0], None)])
        self.assert_isolated(1)

    def test_the_standard_terminal_is_freed_when_its_worker_is_discarded(self):
        self.build((1, 2), job_timeout_s=0.4, hybrid=True)
        gate = threading.Event()
        result = self.broker.run(lambda s, p: gate.wait(10), [(self.accounts[0], None)])[0]
        gate.set()
        self.assertIn("délai dépassé", result.error)
        self.assertIsNone(self.manager.standard_owner)
        self.broker.run(lambda s, p: None, [(self.accounts[1], None)])
        self.assert_standard(2)

    def test_cleanup_never_closes_the_standard_terminal_but_still_cleans_isolated_ones(self):
        self.build((1, 2), hybrid=True)
        standard = TerminalProcess(50, self.template)  # ouvert (manuellement ou par un autre compte)
        isolated = TerminalProcess(51, self.manager.instance_dir(2) / "terminal64.exe")
        self.inspector.processes += [standard, isolated]
        self.broker.prepare(self.accounts)  # nettoyage au démarrage
        self.broker.run(lambda s, p: None, [(a, None) for a in self.accounts])
        self.broker.shutdown()
        self.assertEqual(self.inspector.processes, [standard])
        self.assertEqual(self.inspector.calls, [(51, False)])  # jamais le pid 50

    def test_the_standard_terminal_path_can_be_changed_live_from_the_settings(self):
        self.build((1,), accounts=[make_account(1)], hybrid=True)
        other = Path(self.tmp.name) / "Other" / "terminal64.exe"
        other.parent.mkdir()
        other.write_bytes(b"EXE")
        self.broker.set_base_terminal(str(other))
        self.assertEqual(self.manager.standard_terminal(), other)
        self.broker.run(lambda s, p: None, [(self.accounts[0], None)])
        self.assertEqual(Path(self.fakes[1].init_calls[0]["path"]), other)
        self.assertFalse(self.fakes[1].init_calls[0]["portable"])

    def test_direct_session_follows_the_same_rule_and_frees_the_standard_terminal(self):
        self.build((1, 2), hybrid=True)
        with self.broker.session(self.accounts[0]) as session:
            self.assertTrue(session.is_alive())
            self.assertEqual(self.manager.standard_owner, 1)
        self.assert_standard(1)
        self.assertIsNone(self.manager.standard_owner)


if __name__ == "__main__":
    unittest.main()
