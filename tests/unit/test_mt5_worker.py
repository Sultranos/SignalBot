import atexit
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from v2.brokers.mt5.session import ConnectionPolicy
from v2.brokers.mt5.worker import JobMessage, WorkerConfig, WorkerHandle, WorkerLoop
from v2.core.maintenance import EmergencyJob, SlUpdateJob, run_emergency, run_sl_update
from v2.core.models import SlUpdate
from v2.tests.fake_mt5 import FakeMt5
from v2.tests.fakes import make_account

POLICY = ConnectionPolicy(retries=0, link_wait_s=1.0)
RETRY_POLICY = ConnectionPolicy(retries=2, link_wait_s=1.0)

# Instance « déjà démarrée » (config/accounts.dat présent) : connexion au timeout normal.
WARM_DIR = Path(tempfile.mkdtemp(prefix="sb_warm_"))
(WARM_DIR / "config").mkdir()
(WARM_DIR / "config" / "accounts.dat").write_bytes(b"x")
atexit.register(shutil.rmtree, WARM_DIR, ignore_errors=True)
WARM_EXE = str(WARM_DIR / "terminal64.exe")
COLD_EXE = r"C:\inst\123\terminal64.exe"  # aucun dossier config : démarrage à froid


class FakeManager:
    def __init__(self):
        self.kills: list[tuple[int, tuple]] = []
    def kill_instance(self, login, *, tracked=()):
        self.kills.append((login, tuple(sorted(tracked))))
        return 1


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def make_loop(mt5=None, *, idle_grace_s=10.0, abort=lambda: False, clock=None, manager=None, policy=POLICY, exe=WARM_EXE,
              portable=True):
    mt5 = mt5 or FakeMt5()
    clock = clock or Clock()
    cfg = WorkerConfig(123, exe, r"C:\inst", mt5, policy, idle_grace_s, portable)
    loop = WorkerLoop(mt5, cfg, manager or FakeManager(), abort, clock=clock, sleep=lambda s: None)
    return loop, mt5, clock


def job(func, account=None, payload=None, job_id=1):
    return JobMessage(job_id, func, account or make_account(123), payload)


def whoami(session, payload):
    return session.account


class SessionPersistenceTests(unittest.TestCase):
    def test_the_session_is_reused_without_reauthenticating(self):
        loop, mt5, _ = make_loop()
        for i in range(5):
            self.assertEqual(loop.handle_job(job(whoami, job_id=i)).error, "")
        self.assertEqual(len(mt5.init_calls), 1)  # une seule authentification pour 5 tâches
        self.assertEqual(mt5.shutdown_calls, 0)
        self.assertTrue(loop.has_session)

    def test_hold_false_closes_the_session_immediately(self):
        loop, mt5, _ = make_loop()
        loop.handle_job(job(whoami))
        loop.set_hold(True)
        self.assertEqual(mt5.shutdown_calls, 0)
        loop.set_hold(False)
        self.assertEqual((mt5.shutdown_calls, loop.has_session), (1, False))

    def test_held_session_survives_idleness_forever(self):
        loop, mt5, clock = make_loop(idle_grace_s=10.0)
        loop.handle_job(job(whoami))
        loop.set_hold(True)
        clock.now = 10_000
        loop.on_idle()
        self.assertEqual((mt5.shutdown_calls, loop.has_session), (0, True))

    def test_unheld_session_closes_after_the_grace_period_only(self):
        loop, mt5, clock = make_loop(idle_grace_s=10.0)
        loop.handle_job(job(whoami))
        clock.now = 9.0
        loop.on_idle()
        self.assertTrue(loop.has_session)
        clock.now = 10.5
        loop.on_idle()
        self.assertEqual((mt5.shutdown_calls, loop.has_session), (1, False))

    def test_a_job_after_idle_close_reconnects(self):
        loop, mt5, clock = make_loop(idle_grace_s=1.0)
        loop.handle_job(job(whoami))
        clock.now = 5
        loop.on_idle()
        loop.handle_job(job(whoami))
        self.assertEqual(len(mt5.init_calls), 2)

    def test_changed_credentials_force_a_new_connection(self):
        loop, mt5, _ = make_loop()
        loop.handle_job(job(whoami, make_account(123, password="a")))
        loop.handle_job(job(whoami, make_account(123, password="b")))
        loop.handle_job(job(whoami, make_account(123, server="FTMO-Server2")))
        self.assertEqual((len(mt5.init_calls), mt5.shutdown_calls), (3, 2))

    def test_fresh_configuration_is_used_on_every_task_without_reconnecting(self):
        loop, mt5, _ = make_loop()
        first = loop.handle_job(job(whoami, make_account(123, risk=3.0))).value
        second = loop.handle_job(job(whoami, make_account(123, risk=1.5))).value
        self.assertEqual((first.max_risk_per_trade_pct, second.max_risk_per_trade_pct), (3.0, 1.5))
        self.assertEqual(len(mt5.init_calls), 1)

    def test_a_lost_connection_is_reestablished(self):
        loop, mt5, _ = make_loop()
        loop.handle_job(job(whoami))
        mt5.connected = False
        mt5.initialized = False
        mt5.connected = True
        loop.handle_job(job(whoami))
        self.assertEqual(len(mt5.init_calls), 2)


class FailureTests(unittest.TestCase):
    def test_connection_failure_becomes_an_error_result_and_leaves_no_session(self):
        loop, mt5, _ = make_loop()
        mt5.init_script = [(-6, "Authorization failed")]
        result = loop.handle_job(job(whoami))
        self.assertIn("Connexion MT5 impossible", result.error)
        self.assertFalse(loop.has_session)
        self.assertEqual(loop.handle_job(job(whoami)).error, "")  # le lot suivant retente

    def test_job_exception_is_contained_and_resets_the_session(self):
        loop, mt5, _ = make_loop()

        def boom(session, payload):
            raise ValueError("bug")

        result = loop.handle_job(job(boom))
        self.assertIn("ValueError", result.error)
        self.assertFalse(loop.has_session)
        self.assertEqual(mt5.shutdown_calls, 1)

    def test_ipc_cleanup_is_skipped_while_a_trade_is_tracked(self):
        manager = FakeManager()
        loop, mt5, _ = make_loop(manager=manager, policy=RETRY_POLICY)
        mt5.init_script = [(-10005, "IPC"), (-10005, "IPC")]
        loop.set_hold(True)
        loop.handle_job(job(whoami))
        self.assertEqual(manager.kills, [(123, (123,))])  # `tracked` contient le compte : le manager refuse d'agir

    def test_ipc_cleanup_is_allowed_without_tracked_trade_but_only_after_a_second_failure(self):
        manager = FakeManager()
        loop, mt5, _ = make_loop(manager=manager, policy=RETRY_POLICY)
        mt5.init_script = [(-10005, "IPC")]
        loop.handle_job(job(whoami))
        self.assertEqual(manager.kills, [])  # 1re erreur : on attend le terminal, on ne le tue pas
        loop2, mt5_2, _ = make_loop(manager=manager, policy=RETRY_POLICY)
        mt5_2.init_script = [(-10005, "IPC"), (-10005, "IPC")]
        loop2.handle_job(job(whoami))
        self.assertEqual(manager.kills, [(123, ())])

    def test_the_standard_terminal_is_connected_in_normal_mode_with_the_regular_timeout(self):
        standard = r"C:\Program Files\MetaTrader 5\terminal64.exe"  # aucun dossier config à côté : jamais « à froid »
        loop, mt5, _ = make_loop(exe=standard, portable=False)
        self.assertEqual(loop.handle_job(job(whoami)).error, "")
        call = mt5.init_calls[0]
        self.assertEqual((call["path"], call["portable"], call["timeout"]), (standard, False, 30000))

    def test_an_isolated_instance_is_connected_in_portable_mode(self):
        loop, mt5, _ = make_loop(exe=COLD_EXE, portable=True)
        loop.handle_job(job(whoami))
        self.assertEqual((mt5.init_calls[0]["portable"], mt5.init_calls[0]["timeout"]), (True, 90000))

    def test_ipc_cleanup_never_targets_the_standard_terminal(self):
        manager = FakeManager()
        loop, mt5, _ = make_loop(manager=manager, policy=RETRY_POLICY, exe=r"C:\Program Files\MetaTrader 5\terminal64.exe",
                                 portable=False)
        mt5.init_script = [(-10005, "IPC"), (-10005, "IPC")]
        self.assertEqual(loop.handle_job(job(whoami)).error, "")
        self.assertEqual(manager.kills, [])

    def test_abort_flag_reaches_the_session(self):
        flag = {"v": False}
        loop, _, _ = make_loop(abort=lambda: flag["v"])
        seen = []
        loop.handle_job(job(lambda s, p: seen.append(s.aborted)))
        flag["v"] = True
        loop.handle_job(job(lambda s, p: seen.append(s.aborted)))
        self.assertEqual(seen, [False, True])

    def test_close_releases_the_session(self):
        loop, mt5, _ = make_loop()
        loop.handle_job(job(whoami))
        loop.close()
        loop.close()
        self.assertEqual(mt5.shutdown_calls, 1)


def thread_handle(mt5=None, **kw):
    mt5 = mt5 or FakeMt5()
    cfg = WorkerConfig(123, "exe", "root", mt5, POLICY, kw.get("idle_grace_s", 10.0))
    handle = WorkerHandle(cfg, mode="thread")
    return handle, mt5


class ThreadHandleTests(unittest.TestCase):
    def test_jobs_return_results_through_futures(self):
        handle, mt5 = thread_handle()
        self.addCleanup(handle.stop)
        message = handle.submit(lambda s, p: p * 2, make_account(123), 21).result(5)
        self.assertEqual((message.value, message.error), (42, ""))

    def test_priority_jobs_overtake_queued_ones(self):
        handle, _ = thread_handle()
        self.addCleanup(handle.stop)
        order, gate, started = [], threading.Event(), threading.Event()

        def blocker(session, payload):
            started.set()
            gate.wait(5)

        first = handle.submit(blocker, make_account(123), None)
        started.wait(5)
        normal = handle.submit(lambda s, p: order.append("normal"), make_account(123), None)
        urgent = handle.submit(lambda s, p: order.append("urgent"), make_account(123), None, priority=True)
        gate.set()
        for future in (first, normal, urgent):
            future.result(5)
        self.assertEqual(order, ["urgent", "normal"])

    def test_hold_message_keeps_then_releases_the_session(self):
        handle, mt5 = thread_handle(idle_grace_s=0.0)
        self.addCleanup(handle.stop)
        handle.set_hold(True)
        handle.submit(whoami, make_account(123), None).result(5)
        time.sleep(0.6)  # le délai d'inactivité est nul : seule la retenue garde la session
        self.assertEqual(mt5.shutdown_calls, 0)
        handle.set_hold(False)
        for _ in range(50):
            if mt5.shutdown_calls:
                break
            time.sleep(0.05)
        self.assertEqual(mt5.shutdown_calls, 1)

    def test_hold_messages_keep_their_order_with_jobs(self):
        """Régression : un ancien hold(False) arrivant après la tâche suivante fermait la session au mauvais moment."""
        for _ in range(25):
            handle, mt5 = thread_handle()
            handle.set_hold(False)  # envoyé AVANT la tâche : doit être traité avant elle
            first = handle.submit(whoami, make_account(123), None)
            handle.set_hold(True)  # envoyé APRÈS : doit retenir la session ouverte
            first.result(5)
            handle.submit(whoami, make_account(123), None).result(5)
            self.assertEqual((len(mt5.init_calls), mt5.shutdown_calls), (1, 0))
            handle.stop()

    def test_kill_fails_pending_jobs_without_replaying_them(self):
        handle, _ = thread_handle()
        gate = threading.Event()
        handle.submit(lambda s, p: gate.wait(5), make_account(123), None)
        pending = handle.submit(lambda s, p: "never", make_account(123), None)
        handle.kill()
        gate.set()
        with self.assertRaises(RuntimeError):
            pending.result(2)
        self.assertFalse(handle.alive)
        with self.assertRaises(RuntimeError):
            handle.submit(whoami, make_account(123), None).result(1)

    def test_abort_events_are_forwarded(self):
        handle, _ = thread_handle()
        self.addCleanup(handle.stop)
        seen = []
        handle.request_abort()
        handle.submit(lambda s, p: seen.append(s.aborted), make_account(123), None).result(5)
        handle.clear_abort()
        handle.submit(lambda s, p: seen.append(s.aborted), make_account(123), None).result(5)
        self.assertEqual(seen, [True, False])

    def test_stop_closes_the_session(self):
        handle, mt5 = thread_handle()
        handle.submit(whoami, make_account(123), None).result(5)
        handle.stop()
        self.assertEqual(mt5.shutdown_calls, 1)
        self.assertFalse(handle.alive)


class RealProcessTests(unittest.TestCase):
    """Smoke test avec un vrai processus `spawn` et un faux module MT5 : sérialisation, files et arrêt."""

    def test_a_spawned_worker_executes_core_jobs(self):
        cfg = WorkerConfig(123, "exe", "root", "v2.tests.fake_mt5", POLICY, 10.0)
        handle = WorkerHandle(cfg, mode="process")
        try:
            account = make_account(123)
            report = handle.submit(run_emergency, account, EmergencyJob()).result(60)
            self.assertEqual(report.error, "")
            self.assertEqual((report.value.login, report.value.closed, report.value.failed), (123, 0, 0))
            sl = handle.submit(run_sl_update, account, SlUpdateJob(SlUpdate(1995.0)), priority=True).result(60)
            self.assertEqual((sl.error, sl.value.matched), ("", 0))
            handle.set_hold(True)
            self.assertTrue(handle.alive)
        finally:
            handle.stop(10)
        self.assertFalse(handle.alive)

    def test_a_job_that_cannot_be_pickled_fails_immediately(self):
        cfg = WorkerConfig(123, "exe", "root", "v2.tests.fake_mt5", POLICY, 10.0)
        handle = WorkerHandle(cfg, mode="process")
        try:
            future = handle.submit(lambda s, p: 1, make_account(123), None)
            with self.assertRaises(TypeError):
                future.result(5)
        finally:
            handle.stop(10)

    def test_a_killed_process_fails_its_pending_jobs(self):
        cfg = WorkerConfig(123, "exe", "root", "v2.tests.fake_mt5", POLICY, 10.0)
        handle = WorkerHandle(cfg, mode="process")
        handle.submit(run_emergency, make_account(123), EmergencyJob()).result(60)  # worker démarré
        handle.kill()
        self.assertFalse(handle.alive)


if __name__ == "__main__":
    unittest.main()
