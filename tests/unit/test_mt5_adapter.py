import tempfile
import threading
import unittest
from pathlib import Path

from v2.brokers.mt5.adapter import Mt5Broker
from v2.brokers.mt5.session import ConnectionPolicy
from v2.brokers.mt5.terminals import TerminalManager, TerminalProcess
from v2.core import events as ev
from v2.core.engine import Engine
from v2.core.events import EventBus
from v2.core.maintenance import EmergencyJob, run_emergency
from v2.core.models import RiskMode, SlUpdate, TradingParams
from v2.core.pipeline import EntryJob, run_entry
from v2.storage import SqliteStorage
from v2.tests.fake_mt5 import FakeMt5
from v2.tests.fakes import make_account, make_signal
from v2.tests.unit.test_mt5_terminals import FakeInspector

PARAMS = TradingParams(sniper_wait_s=0.0)
POLICY = ConnectionPolicy(retries=0, link_wait_s=1.0)


def quiet_fake(login):
    fake = FakeMt5(login=login)
    fake.quotes["XAUUSD"] = (2000.0, 2000.0)
    return fake


class BrokerTestCase(unittest.TestCase):
    def build(self, logins=(1, 2), *, with_template=True, job_timeout_s=30.0, idle_grace_s=30.0, accounts=None,
              hybrid=False):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        template = base / "MT5" / "terminal64.exe"
        if with_template:
            template.parent.mkdir()
            template.write_bytes(b"EXE")
        self.template = template
        self.inspector = FakeInspector()
        self.manager = TerminalManager(base / "instances", template, self.inspector, grace_s=0.0,
                                       sleep=lambda s: None, hybrid=hybrid)
        self.fakes = {login: quiet_fake(login) for login in logins}
        self.broker = Mt5Broker(self.manager, policy=POLICY, job_timeout_s=job_timeout_s, mode="thread",
                                mt5_module=self.fakes, idle_grace_s=idle_grace_s)
        self.addCleanup(self.broker.shutdown)
        self.accounts = accounts or [make_account(1, live=True), make_account(2, live=False)]
        self.storage = SqliteStorage()
        self.addCleanup(self.storage.close)
        self.bus = EventBus()
        self.events, _ = self.bus.queue()
        self.engine = Engine(self.broker, self.storage, self.bus, PARAMS)

    def warm(self, *logins):
        """Simule des instances déjà démarrées une fois (MT5 a écrit `config/accounts.dat`)."""
        for login in logins:
            config = self.manager.instance_dir(login) / "config"
            config.mkdir(parents=True, exist_ok=True)
            (config / "accounts.dat").write_bytes(b"x")

    def emitted(self, *types):
        out = []
        while not self.events.empty():
            event = self.events.get_nowait()
            if not types or isinstance(event, types):
                out.append(event)
        return out


class ParallelExecutionTests(BrokerTestCase):
    def test_a_signal_is_executed_on_every_account_through_isolated_terminals(self):
        self.build()
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertEqual([len(f.positions) for f in self.fakes.values()], [2, 2])
        for login, fake in self.fakes.items():
            call = fake.init_calls[0]
            self.assertTrue(call["portable"])
            self.assertTrue(self.manager.owns(call["path"]))
            self.assertEqual(Path(call["path"]).parent.name, str(login))
            self.assertNotEqual(Path(call["path"]), Path(self.tmp.name) / "MT5" / "terminal64.exe")

    def test_each_account_is_sized_from_its_own_equity_and_risk(self):
        self.build()
        self.fakes[2].equity = 20000.0
        self.engine.handle_signal(make_signal(), self.accounts)
        lots = {login: round(sum(r["volume"] for r in f.sent), 2) for login, f in self.fakes.items()}
        self.assertEqual(lots, {1: 0.30, 2: 0.99})  # 3 % de 10 000 ; 4.99 % de 20 000 (plancher de pas 0.01)

    def test_accounts_run_in_parallel_not_one_after_the_other(self):
        self.build()
        barrier = threading.Barrier(2, timeout=5)

        def rendezvous(session, payload):
            barrier.wait()  # ne passe que si les DEUX workers exécutent leur tâche en même temps
            return session.account.login

        results = self.broker.run(rendezvous, [(a, None) for a in self.accounts])
        self.assertEqual([(r.login, r.value, r.error) for r in results], [(1, 1, ""), (2, 2, "")])

    def test_results_keep_the_order_of_the_jobs(self):
        self.build()
        results = self.broker.run(lambda s, p: s.account.login, [(self.accounts[1], None), (self.accounts[0], None)])
        self.assertEqual([r.value for r in results], [2, 1])

    def test_a_connection_failure_on_one_account_does_not_block_the_other(self):
        self.build()
        self.fakes[1].init_script = [(-6, "Authorization failed")]
        results = self.broker.run(lambda s, p: s.account.login, [(a, None) for a in self.accounts])
        self.assertIn("Connexion MT5 impossible", results[0].error)
        self.assertEqual((results[1].value, results[1].error), (2, ""))


class MissingTemplateTests(BrokerTestCase):
    def test_no_template_is_reported_per_account_never_a_shared_terminal(self):
        from unittest import mock
        from v2.brokers.mt5 import terminals as terminals_module
        self.build(with_template=False)
        with mock.patch.object(terminals_module, "TEMPLATE_TERMINAL", Path(self.tmp.name) / "nowhere.exe"):
            results = self.broker.run(lambda s, p: 1, [(a, None) for a in self.accounts])
        self.assertTrue(all("modèle" in r.error for r in results))
        self.assertEqual([f.init_calls for f in self.fakes.values()], [[], []])


class SessionKeepAliveTests(BrokerTestCase):
    def test_one_authentication_for_many_tracking_cycles(self):
        self.build((1,), accounts=[make_account(1)])
        self.engine.handle_signal(make_signal(), self.accounts)
        fake = self.fakes[1]
        for _ in range(20):
            self.engine.track_once(self.accounts)
        self.assertEqual(len(fake.init_calls), 1)  # zéro ré-authentification
        self.assertEqual(fake.shutdown_calls, 0)

    def test_session_closes_as_soon_as_no_trade_is_tracked(self):
        self.build((1,), accounts=[make_account(1)])
        self.engine.handle_signal(make_signal(), self.accounts)
        fake = self.fakes[1]
        self.assertEqual(fake.shutdown_calls, 0)
        fake.positions.clear()  # le broker a tout clôturé
        self.engine.track_once(self.accounts)
        self.assertTrue(self._wait(lambda: fake.shutdown_calls == 1))
        self.assertEqual(fake.initialized, False)

    def test_account_without_tracked_trade_releases_its_session_while_the_other_keeps_it(self):
        self.build()
        # compte 1 : trade suivi (2 TP) ; compte 2 : signal à 1 TP donc rien à suivre
        self.engine.handle_signal(make_signal(), [self.accounts[0]])
        self.engine.handle_signal(make_signal(signal_id="s2", message_id=2, tps=(2010.0,)), [self.accounts[1]])
        self.assertEqual(self.fakes[1].shutdown_calls, 0)
        self.assertTrue(self._wait(lambda: self.fakes[2].shutdown_calls == 1))

    def test_idle_unheld_session_is_closed_by_the_worker_itself(self):
        self.build((1,), accounts=[make_account(1)], idle_grace_s=0.3)
        self.broker.run(lambda s, p: None, [(self.accounts[0], None)])
        self.assertTrue(self._wait(lambda: self.fakes[1].shutdown_calls == 1, timeout=5))

    @staticmethod
    def _wait(predicate, timeout=3.0):
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False


class EmergencyEndToEndTests(BrokerTestCase):
    def test_emergency_closes_every_position_and_releases_the_sessions(self):
        self.build()
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertEqual([len(f.positions) for f in self.fakes.values()], [2, 2])
        outcome = self.engine.close_all_positions(self.accounts)
        self.assertEqual((outcome.closed, outcome.failed), (4, 0))
        self.assertEqual([len(f.positions) for f in self.fakes.values()], [0, 0])
        self.assertEqual(self.storage.trades.list_open(), [])

    def test_abort_flag_reaches_running_and_future_workers(self):
        self.build((1,), accounts=[make_account(1)])
        self.broker.run(lambda s, p: None, [(self.accounts[0], None)])  # worker créé
        self.broker.request_abort()
        seen = self.broker.run(lambda s, p: s.aborted, [(self.accounts[0], None)])[0].value
        report = self.broker.run(run_entry, [(self.accounts[0], EntryJob(make_signal(), PARAMS))])[0].value
        self.assertTrue(seen)
        self.assertIn("Interrompu", report.error)
        self.assertEqual(self.fakes[1].sent, [])
        self.broker.clear_abort()
        self.assertFalse(self.broker.run(lambda s, p: s.aborted, [(self.accounts[0], None)])[0].value)

    def test_emergency_overtakes_a_busy_worker(self):
        self.build((1,), accounts=[make_account(1)])
        gate, started = threading.Event(), threading.Event()
        order = []

        def slow(session, payload):
            started.set()
            gate.wait(10)
            order.append("slow")

        handle = self.broker._handle_for(self.accounts[0])
        slow_future = handle.submit(slow, self.accounts[0], None)
        started.wait(5)
        queued = handle.submit(lambda s, p: order.append("queued"), self.accounts[0], None)
        urgent = handle.submit(lambda s, p: order.append("emergency"), self.accounts[0], None, priority=True)
        gate.set()
        for future in (slow_future, queued, urgent):
            future.result(5)
        self.assertEqual(order, ["slow", "emergency", "queued"])


class SlUpdateEndToEndTests(BrokerTestCase):
    def test_sl_message_updates_real_positions_and_tracked_trades(self):
        self.build((1,), accounts=[make_account(1)])
        self.engine.handle_signal(make_signal(), self.accounts)
        self.engine.handle_sl_update(SlUpdate(1995.0, "XAUUSD"), self.accounts)
        self.assertEqual({p.sl for p in self.fakes[1].positions.values()}, {1995.0})
        self.assertEqual([t.stop_loss for t in self.storage.trades.list_open()], [1995.0])
        self.assertEqual(len(self.fakes[1].init_calls), 1)  # la même session sert l'entrée et l'ajustement


class RealProcessIntegrationTests(unittest.TestCase):
    """Vrais processus `spawn` (un par terminal) avec le faux module MT5 : parallélisme, priorité et relais des logs."""

    def test_two_isolated_workers_run_core_jobs_and_forward_their_logs(self):
        import logging
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            template = base / "MT5" / "terminal64.exe"
            template.parent.mkdir()
            template.write_bytes(b"EXE")
            manager = TerminalManager(base / "instances", template, FakeInspector(), grace_s=0.0, sleep=lambda s: None,
                                      hybrid=False)
            broker = Mt5Broker(manager, policy=POLICY, job_timeout_s=120, mode="process", mt5_module="v2.tests.fake_mt5")
            try:
                accounts = [make_account(1), make_account(2, live=False)]
                with self.assertLogs("v2.brokers.mt5.session", level=logging.INFO) as logs:
                    results = broker.run(run_emergency, [(a, EmergencyJob()) for a in accounts], priority=True)
                    broker.hold_sessions({1})
                    again = broker.run(run_emergency, [(a, EmergencyJob()) for a in accounts])
                    import time
                    deadline = time.monotonic() + 5  # le relais des logs est asynchrone
                    while time.monotonic() < deadline and sum("Session MT5 ouverte" in l for l in logs.output) < 2:
                        time.sleep(0.05)
                self.assertEqual([(r.login, r.error, r.value.failed) for r in results], [(1, "", 0), (2, "", 0)])
                self.assertEqual([r.error for r in again], ["", ""])
                self.assertGreaterEqual(sum("Session MT5 ouverte" in line for line in logs.output), 2)  # logs des workers relayés
                self.assertTrue(manager.instance_dir(1).is_dir() and manager.instance_dir(2).is_dir())
            finally:
                broker.shutdown()
            self.assertFalse(manager.instance_dir(2).exists())  # compte sans trade suivi : instance supprimée
            self.assertTrue(manager.instance_dir(1).is_dir())  # compte retenu : instance conservée


class FailureHandlingTests(BrokerTestCase):
    def test_hung_worker_is_stopped_reported_and_replaced_never_replayed(self):
        self.build((1,), accounts=[make_account(1)], job_timeout_s=0.4)
        self.warm(1)  # une instance à froid bénéficie d'un délai allongé (voir test dédié)
        gate = threading.Event()
        self.inspector.processes.append(TerminalProcess(77, self.manager.instance_dir(1) / "terminal64.exe"))
        result = self.broker.run(lambda s, p: gate.wait(10), [(self.accounts[0], None)])[0]
        gate.set()
        self.assertIn("délai dépassé", result.error)
        self.assertEqual(self.inspector.processes, [])  # le terminal isolé orphelin est fermé
        again = self.broker.run(lambda s, p: "ok", [(self.accounts[0], None)])[0]
        self.assertEqual((again.value, again.error), ("ok", ""))  # un nouveau worker prend le relais

    def test_connection_failure_is_an_error_result_and_orders_never_leave(self):
        self.build((1,), accounts=[make_account(1)])
        self.fakes[1].init_script = [(-6, "Authorization failed")]
        result = self.broker.run(run_entry, [(self.accounts[0], EntryJob(make_signal(), PARAMS))])[0]
        self.assertIn("Connexion MT5 impossible", result.error)
        self.assertEqual(self.fakes[1].sent, [])

    def test_engine_reports_worker_failures_and_continues(self):
        self.build()
        self.fakes[1].init_script = [(-6, "Authorization failed")]
        self.engine.handle_signal(make_signal(), self.accounts)
        self.assertEqual(len(self.emitted(ev.WorkerFailed)), 1)
        self.assertEqual(len(self.fakes[2].positions), 2)


class LifecycleTests(BrokerTestCase):
    def test_prepare_cleans_stale_terminals_but_spares_tracked_accounts(self):
        self.build()
        self.inspector.processes += [TerminalProcess(1, self.manager.instance_dir(1) / "terminal64.exe"),
                                     TerminalProcess(2, self.manager.instance_dir(2) / "terminal64.exe")]
        self.broker.hold_sessions({2})
        self.broker.prepare(self.accounts)
        self.assertEqual([p.pid for p in self.inspector.processes], [2])
        self.assertTrue(self.manager.instance_dir(1).is_dir() and self.manager.instance_dir(2).is_dir())

    def test_shutdown_removes_instances_without_tracked_trades_only(self):
        self.build()
        self.engine.handle_signal(make_signal(), [self.accounts[0]])  # trade suivi sur 1
        self.engine.handle_signal(make_signal(signal_id="s2", message_id=2, tps=(2010.0,)), [self.accounts[1]])
        self.broker.shutdown()
        self.assertTrue(self.manager.instance_dir(1).is_dir())
        self.assertFalse(self.manager.instance_dir(2).exists())
        self.assertEqual(self.fakes[1].shutdown_calls, 1)  # session fermée à l'arrêt

    def test_ephemeral_session_context_manager(self):
        self.build((1,), accounts=[make_account(1)])
        with self.broker.session(self.accounts[0]) as session:
            self.assertEqual(session.account_state("XAUUSD").equity, 10000.0)
        self.assertEqual(self.fakes[1].shutdown_calls, 1)

    def test_runs_after_shutdown_start_fresh_workers(self):
        self.build((1,), accounts=[make_account(1)])
        self.broker.run(lambda s, p: 1, [(self.accounts[0], None)])
        self.broker.shutdown()
        self.assertEqual(self.broker.run(lambda s, p: 2, [(self.accounts[0], None)])[0].value, 2)


class EngagedModeThroughMt5Tests(BrokerTestCase):
    def test_engaged_mode_respects_the_live_cap_end_to_end(self):
        self.build((1,), accounts=[make_account(1, live=True)])
        self.engine.set_params(TradingParams(sniper_wait_s=0.0, risk_mode=RiskMode.ENGAGED))
        self.engine.handle_signal(make_signal(), self.accounts)
        trade = self.storage.trades.list_open()[0]
        immediate = sum(r["volume"] for r in self.fakes[1].sent)
        total = immediate + sum(f.lots for f in trade.deferred)
        self.assertAlmostEqual(total * 1000 / 10000 * 100, 3.0)  # 3 % du capital au maximum, fractions différées comprises


if __name__ == "__main__":
    unittest.main()
