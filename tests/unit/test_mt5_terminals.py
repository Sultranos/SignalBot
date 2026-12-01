import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from v2.brokers.mt5 import terminals as terminals_module
from v2.brokers.mt5.terminals import TerminalError, TerminalManager, TerminalProcess, WindowsProcessInspector


class FakeInspector:
    def __init__(self, graceful_works=True):
        self.processes: list[TerminalProcess] = []
        self.calls: list[tuple[int, bool]] = []
        self.graceful_works = graceful_works

    def list_terminals(self):
        return list(self.processes)

    def terminate(self, pid, force=False):
        self.calls.append((pid, force))
        if force or self.graceful_works:
            self.processes = [p for p in self.processes if p.pid != pid]


class TerminalTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.template_dir = base / "MetaTrader 5"
        self.template_dir.mkdir()
        (self.template_dir / "terminal64.exe").write_bytes(b"EXE")
        (self.template_dir / "metaeditor64.exe").write_bytes(b"EDITOR")
        (self.template_dir / "Bases").mkdir()  # sous-dossier : non cloné
        self.template = self.template_dir / "terminal64.exe"
        self.root = base / "instances"
        self.inspector = FakeInspector()
        self.manager = TerminalManager(self.root, self.template, self.inspector, grace_s=1.0,
                                       sleep=lambda s: None, monotonic=iter(i * 0.5 for i in range(1000)).__next__)

    def proc(self, pid, login=None, exe=None):
        path = exe or (self.root / str(login) / "terminal64.exe")
        process = TerminalProcess(pid, path)
        self.inspector.processes.append(process)
        return process


class InstanceTests(TerminalTestCase):
    def test_instance_is_a_private_clone_never_the_template(self):
        exe = self.manager.ensure_instance(123)
        self.assertEqual(exe, self.root / "123" / "terminal64.exe")
        self.assertNotEqual(exe, self.template)
        self.assertEqual(exe.read_bytes(), b"EXE")
        self.assertTrue((self.root / "123" / "metaeditor64.exe").is_file())
        self.assertFalse((self.root / "123" / "Bases").exists())
        self.assertTrue((self.root / "123" / ".ready").is_file())

    def test_creation_is_idempotent_and_keeps_instance_data(self):
        exe = self.manager.ensure_instance(123)
        (exe.parent / "Config.ini").write_text("data", encoding="utf-8")
        self.assertEqual(self.manager.ensure_instance(123), exe)
        self.assertEqual((exe.parent / "Config.ini").read_text(encoding="utf-8"), "data")

    def test_each_account_gets_its_own_folder(self):
        self.assertNotEqual(self.manager.ensure_instance(1).parent, self.manager.ensure_instance(2).parent)

    def test_falls_back_to_copy_when_hardlinks_are_impossible(self):
        with mock.patch.object(terminals_module.os, "link", side_effect=OSError("cross-device")):
            exe = self.manager.ensure_instance(5)
        self.assertEqual(exe.read_bytes(), b"EXE")

    def test_template_priority_hint_then_setting_then_default(self):
        other = self.template_dir.parent / "Other" / "terminal64.exe"
        other.parent.mkdir()
        other.write_bytes(b"OTHER")
        self.assertEqual(self.manager.find_template(other), other)
        self.assertEqual(self.manager.find_template(None), self.template)
        self.assertEqual(self.manager.find_template(self.template_dir.parent / "missing.exe"), self.template)

    def test_no_template_is_an_explicit_error_never_a_silent_shared_terminal(self):
        manager = TerminalManager(self.root, None, self.inspector)
        with mock.patch.object(terminals_module, "TEMPLATE_TERMINAL", Path(self.tmp.name) / "nowhere.exe"):
            with self.assertRaises(TerminalError):
                manager.ensure_instance(1)

    def test_an_instance_folder_is_never_accepted_as_template(self):
        exe = self.manager.ensure_instance(1)
        manager = TerminalManager(self.root, exe, self.inspector)
        with mock.patch.object(terminals_module, "TEMPLATE_TERMINAL", Path(self.tmp.name) / "nowhere.exe"):
            with self.assertRaises(TerminalError):
                manager.find_template(None)


class OwnershipTests(TerminalTestCase):
    def test_owns_only_paths_inside_the_instances_root(self):
        self.assertTrue(self.manager.owns(self.root / "123" / "terminal64.exe"))
        self.assertFalse(self.manager.owns(self.template))
        self.assertFalse(self.manager.owns(Path(str(self.root) + "x") / "1" / "terminal64.exe"))  # préfixe voisin
        self.assertFalse(self.manager.owns(self.root))

    def test_login_of(self):
        self.assertEqual(self.manager.login_of(self.proc(1, 123)), 123)
        self.assertIsNone(self.manager.login_of(self.proc(2, exe=self.template)))
        self.assertIsNone(self.manager.login_of(TerminalProcess(3, self.root / "not-a-login" / "terminal64.exe")))

    def test_bot_and_foreign_processes_are_separated(self):
        mine, shared = self.proc(1, 123), self.proc(2, exe=self.template)
        self.assertEqual(self.manager.bot_processes(), [mine])
        self.assertEqual(self.manager.foreign_processes(), [shared])


class CleanupTests(TerminalTestCase):
    def test_kill_instance_stops_only_that_accounts_terminal(self):
        self.proc(1, 111), self.proc(2, 222)
        self.assertEqual(self.manager.kill_instance(111), 1)
        self.assertEqual([p.pid for p in self.inspector.processes], [2])

    def test_a_tracked_account_is_never_touched(self):
        self.proc(1, 111)
        self.assertEqual(self.manager.kill_instance(111, tracked={111}), 0)
        self.assertEqual(self.inspector.calls, [])
        self.assertEqual(len(self.inspector.processes), 1)

    def test_the_shared_terminal_is_never_stopped(self):
        shared = self.proc(9, exe=self.template)
        self.manager.cleanup_stale(set())
        self.manager.kill_instance(111)
        self.manager._stop(shared)  # même un appel direct est refusé : le terminal n'appartient pas au bot
        self.assertEqual(self.inspector.calls, [])
        self.assertEqual(self.inspector.processes, [shared])

    def test_cleanup_stale_spares_tracked_accounts(self):
        self.proc(1, 111), self.proc(2, 222), self.proc(3, 333), self.proc(4, exe=self.template)
        self.assertEqual(self.manager.cleanup_stale({222}), [111, 333])
        self.assertEqual(sorted(p.pid for p in self.inspector.processes), [2, 4])

    def test_graceful_stop_is_tried_first_and_force_only_if_needed(self):
        self.proc(1, 111)
        self.manager.kill_instance(111)
        self.assertEqual(self.inspector.calls, [(1, False)])

    def test_stubborn_process_is_forced(self):
        self.inspector.graceful_works = False
        self.proc(1, 111)
        self.manager.kill_instance(111)
        self.assertEqual(self.inspector.calls, [(1, False), (1, True)])
        self.assertEqual(self.inspector.processes, [])

    def test_remove_unused_keeps_tracked_instances(self):
        for login in (111, 222, 333):
            self.manager.ensure_instance(login)
        self.proc(1, 111), self.proc(2, 222)
        self.assertEqual(self.manager.remove_unused({222}), [111, 333])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["222"])
        self.assertEqual([p.pid for p in self.inspector.processes], [2])

    def test_remove_unused_without_root(self):
        self.assertEqual(self.manager.remove_unused(set()), [])


class StandardTerminalTests(TerminalTestCase):
    def test_the_default_standard_terminal_is_program_files(self):
        self.assertEqual(terminals_module.TEMPLATE_TERMINAL, Path(r"C:\Program Files\MetaTrader 5\terminal64.exe"))
        manager = TerminalManager(self.root, None, self.inspector)
        with mock.patch.object(terminals_module, "TEMPLATE_TERMINAL", self.template):
            self.assertEqual(manager.standard_terminal(), self.template)
        with mock.patch.object(terminals_module, "TEMPLATE_TERMINAL", Path(self.tmp.name) / "nowhere.exe"):
            self.assertIsNone(manager.standard_terminal())

    def test_the_configured_terminal_wins_over_the_default(self):
        self.assertEqual(self.manager.standard_terminal(), self.template)

    def test_the_standard_terminal_is_used_directly_in_normal_mode_without_any_clone(self):
        assignment = self.manager.acquire(1, allow_standard=True)
        self.assertEqual((assignment.exe, assignment.portable), (self.template, False))
        self.assertEqual(self.manager.standard_owner, 1)
        self.assertFalse(self.manager.instance_dir(1).exists())
        self.assertEqual(self.manager.acquire(1, allow_standard=True), assignment)  # idempotent pour son titulaire

    def test_only_one_account_holds_the_standard_terminal_the_others_get_isolated_instances(self):
        first = self.manager.acquire(1, allow_standard=True)
        second = self.manager.acquire(2, allow_standard=True)
        self.assertEqual((first.exe, first.portable), (self.template, False))
        self.assertTrue(second.portable)
        self.assertEqual(second.exe, self.root / "2" / "terminal64.exe")
        self.assertEqual(self.manager.standard_owner, 1)

    def test_without_permission_or_in_non_hybrid_mode_the_instance_is_isolated(self):
        self.assertTrue(self.manager.acquire(1).portable)
        manager = TerminalManager(self.root, self.template, self.inspector, hybrid=False)
        assignment = manager.acquire(1, allow_standard=True)
        self.assertTrue(assignment.portable)
        self.assertTrue(manager.owns(assignment.exe))
        self.assertIsNone(manager.standard_owner)

    def test_release_frees_the_terminal_for_another_account(self):
        self.manager.acquire(1, allow_standard=True)
        self.manager.release_standard(2)  # pas le titulaire : sans effet
        self.assertEqual(self.manager.standard_owner, 1)
        self.manager.release_standard(1)
        self.assertEqual(self.manager.acquire(2, allow_standard=True).exe, self.template)

    def test_an_account_moved_to_an_isolated_instance_gives_back_the_standard_terminal(self):
        self.manager.acquire(1, allow_standard=True)
        self.assertTrue(self.manager.acquire(1, allow_standard=False).portable)
        self.assertIsNone(self.manager.standard_owner)

    def test_without_any_standard_terminal_there_is_nothing_to_clone_either(self):
        manager = TerminalManager(self.root, None, self.inspector)
        with mock.patch.object(terminals_module, "TEMPLATE_TERMINAL", Path(self.tmp.name) / "nowhere.exe"):
            with self.assertRaises(TerminalError):
                manager.acquire(1, allow_standard=True)

    def test_is_standard_recognises_the_configured_and_the_default_terminal(self):
        self.assertTrue(self.manager.is_standard(self.template))
        with mock.patch.object(terminals_module, "TEMPLATE_TERMINAL", Path(r"C:\Program Files\MetaTrader 5\terminal64.exe")):
            self.assertTrue(self.manager.is_standard(r"C:\Program Files\MetaTrader 5\terminal64.exe"))
            self.assertFalse(self.manager.is_standard(self.root / "1" / "terminal64.exe"))

    def test_the_standard_terminal_is_never_stopped_even_when_an_account_uses_it(self):
        self.manager.acquire(1, allow_standard=True)
        standard = self.proc(9, exe=self.template)
        isolated = self.proc(10, 2)
        self.assertEqual(self.manager.kill_instance(1), 0)
        self.assertEqual(self.manager.cleanup_stale(set()), [2])
        self.manager.remove_unused(set())
        self.manager._stop(standard)
        self.assertEqual(self.inspector.processes, [standard])
        self.assertEqual(self.inspector.calls, [(isolated.pid, False)])

    def test_stop_refuses_the_standard_terminal_even_if_it_lived_inside_the_instances_folder(self):
        inside = self.root / "7" / "terminal64.exe"
        manager = TerminalManager(self.root, inside, self.inspector)
        process = TerminalProcess(3, inside)
        self.inspector.processes.append(process)
        manager._stop(process)
        self.assertEqual(self.inspector.calls, [])

    def test_a_dedicated_terminal_does_not_consume_the_standard_terminal(self):
        dedicated_dir = Path(self.tmp.name) / "FTMO"
        dedicated_dir.mkdir()
        (dedicated_dir / "terminal64.exe").write_bytes(b"EXE")
        assignment = self.manager.acquire(1, str(dedicated_dir / "terminal64.exe"), allow_standard=True)
        self.assertEqual((assignment.exe, assignment.portable), (dedicated_dir / "terminal64.exe", True))
        self.assertIsNone(self.manager.standard_owner)


class WindowsInspectorTests(unittest.TestCase):
    def test_parses_cim_output(self):
        output = "123|C:\\Users\\x\\inst\\1\\terminal64.exe\r\n456|C:\\Program Files\\MetaTrader 5\\terminal64.exe\r\nbad line\r\n789|\r\n"
        with mock.patch.object(terminals_module.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, stdout=output)):
            found = WindowsProcessInspector().list_terminals()
        self.assertEqual([(p.pid, p.exe.name) for p in found], [(123, "terminal64.exe"), (456, "terminal64.exe")])

    def test_powershell_failure_gives_an_empty_list(self):
        with mock.patch.object(terminals_module.subprocess, "run", side_effect=OSError):
            self.assertEqual(WindowsProcessInspector().list_terminals(), [])

    def test_terminate_builds_taskkill_commands(self):
        with mock.patch.object(terminals_module.subprocess, "run") as run:
            WindowsProcessInspector().terminate(12)
            WindowsProcessInspector().terminate(12, force=True)
        self.assertEqual([c.args[0] for c in run.call_args_list], [["taskkill", "/PID", "12"], ["taskkill", "/F", "/PID", "12"]])


if __name__ == "__main__":
    unittest.main()
