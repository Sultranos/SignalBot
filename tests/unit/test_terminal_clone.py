import tempfile
import unittest
from pathlib import Path
from unittest import mock

from v2.brokers.mt5 import terminals as terminals_module
from v2.brokers.mt5.clone import (
    EXPERTS_SECTION, clean_terminal_path, copy_installation, is_cold_exe, is_writable_dir, prepare_config,
)
from v2.brokers.mt5.session import initialize_kwargs
from v2.brokers.mt5.terminals import CLONE_VERSION, TerminalError, TerminalManager
from v2.tests.fakes import make_account
from v2.tests.unit.test_mt5_terminals import FakeInspector


def make_install(base: Path, name="MT5", with_data=True) -> Path:
    """Installation MT5 factice, à l'image du vrai build 6318 mesuré."""
    folder = base / name
    (folder / "Config").mkdir(parents=True)
    for file in ("terminal64.exe", "MetaEditor64.exe", "metatester64.exe", "uninstall.exe"):
        (folder / file).write_bytes(b"EXE")
    (folder / "Config" / "servers.dat").write_bytes(b"servers")
    (folder / "Config" / "terminal.lic").write_bytes(b"lic")
    if with_data:
        (folder / "Config" / "accounts.dat").write_bytes(b"SECRET-ACCOUNTS")  # état d'une vraie installation
        (folder / "Config" / "common.ini").write_text("[Common]\nLogin=999\n", encoding="utf-16")
        (folder / "Config" / "terminal.ini").write_bytes(b"ini")
        (folder / "Bases" / "Default").mkdir(parents=True)
        (folder / "Bases" / "Default" / "big.dat").write_bytes(b"B" * 1000)
        (folder / "Logs").mkdir()
        (folder / "Logs" / "today.log").write_bytes(b"log")
        (folder / "Tester" / "cache").mkdir(parents=True)
        (folder / "Tester" / "cache" / "x.tst").write_bytes(b"t")
        (folder / "MQL5" / "Experts").mkdir(parents=True)
        (folder / "MQL5" / "Experts" / "bot.ex5").write_bytes(b"ex5")
        (folder / "MQL5" / "Logs").mkdir()
        (folder / "MQL5" / "Logs" / "e.log").write_bytes(b"log")
        (folder / "Profiles").mkdir()
        (folder / "Profiles" / "p.chr").write_bytes(b"p")
    return folder


class CloneTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.src = make_install(self.base)
        nowhere = self.base / "nowhere.exe"
        patcher = mock.patch.object(terminals_module, "TEMPLATE_TERMINAL", nowhere)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager = TerminalManager(self.base / "inst", self.src / "terminal64.exe", FakeInspector(), grace_s=0.0,
                                       sleep=lambda s: None)

    def names(self, folder: Path) -> set[str]:
        return {p.relative_to(folder).as_posix().lower() for p in folder.rglob("*")}


class FullCloneTests(CloneTestCase):
    def test_the_whole_installation_is_copied_including_the_server_list(self):
        exe = self.manager.ensure_instance(1)
        inst = exe.parent
        names = self.names(inst)
        for needed in ("terminal64.exe", "metaeditor64.exe", "config/servers.dat", "config/terminal.lic",
                       "mql5/experts/bot.ex5", "profiles/p.chr"):
            self.assertIn(needed, names)
        self.assertEqual((inst / "Config" / "servers.dat").read_bytes(), b"servers")

    def test_logs_caches_and_heavy_data_folders_are_not_copied(self):
        names = self.names(self.manager.ensure_instance(1).parent)
        self.assertFalse([n for n in names if n.startswith(("bases", "tester", "logs")) or "/logs" in n or "cache" in n])

    def test_the_source_user_state_is_never_carried_over(self):
        inst = self.manager.ensure_instance(1).parent
        self.assertFalse((inst / "Config" / "accounts.dat").exists())  # comptes enregistrés de l'utilisateur
        self.assertNotIn("999", (inst / "Config" / "common.ini").read_text(encoding="utf-16"))  # son dernier login
        self.assertFalse((inst / "Config" / "terminal.ini").exists())

    def test_algo_trading_is_enabled_in_a_utf16_common_ini(self):
        inst = self.manager.ensure_instance(1).parent
        raw = (inst / "Config" / "common.ini").read_bytes()
        self.assertEqual(raw[:2], b"\xff\xfe")  # BOM UTF-16 attendu par MT5
        self.assertEqual(raw.decode("utf-16"), EXPERTS_SECTION)

    def test_a_fresh_clone_is_a_cold_start_and_the_source_is_untouched(self):
        exe = self.manager.ensure_instance(1)
        self.assertTrue(is_cold_exe(exe))
        self.assertTrue((self.src / "Config" / "accounts.dat").exists())
        self.assertEqual((self.src / "Config" / "common.ini").read_text(encoding="utf-16"), "[Common]\nLogin=999\n")

    def test_data_files_are_real_copies_never_hardlinks_of_the_source(self):
        inst = self.manager.ensure_instance(1).parent
        (inst / "Config" / "servers.dat").write_bytes(b"modified by the instance")
        self.assertEqual((self.src / "Config" / "servers.dat").read_bytes(), b"servers")

    def test_a_ready_instance_is_reused_without_copying_again(self):
        exe = self.manager.ensure_instance(1)
        (exe.parent / "Config" / "servers.dat").write_bytes(b"updated by MT5")
        with mock.patch.object(terminals_module, "copy_installation") as copy:
            self.assertEqual(self.manager.ensure_instance(1), exe)
        copy.assert_not_called()
        self.assertEqual((exe.parent / "Config" / "servers.dat").read_bytes(), b"updated by MT5")

    def test_an_old_files_only_instance_is_completed_without_touching_what_exists(self):
        old = self.manager.instance_dir(1)
        old.mkdir(parents=True)
        (old / "terminal64.exe").write_bytes(b"OLD-EXE")
        (old / ".ready").touch()  # marqueur vide de l'ancienne méthode
        exe = self.manager.ensure_instance(1)
        self.assertEqual(exe.read_bytes(), b"OLD-EXE")
        self.assertTrue((old / "Config" / "servers.dat").is_file())  # le fichier manquant à l'origine du -10005
        self.assertEqual((old / ".ready").read_text(), CLONE_VERSION)

    def test_a_user_changed_common_ini_is_never_overwritten(self):
        inst = self.manager.ensure_instance(1).parent
        (inst / "Config" / "common.ini").write_text("[Experts]\r\nAllowLiveTrading=0\r\n", encoding="utf-16")
        prepare_config(inst)
        self.assertIn("AllowLiveTrading=0", (inst / "Config" / "common.ini").read_text(encoding="utf-16"))

    def test_each_account_gets_its_own_independent_instance(self):
        a, b = self.manager.ensure_instance(1), self.manager.ensure_instance(2)
        self.assertNotEqual(a.parent, b.parent)
        (a.parent / "Config" / "servers.dat").write_bytes(b"only 1")
        self.assertEqual((b.parent / "Config" / "servers.dat").read_bytes(), b"servers")

    def test_unreadable_files_are_reported_but_do_not_abort_the_clone(self):
        real = terminals_module.copy_installation
        with mock.patch("v2.brokers.mt5.clone.shutil.copy2", side_effect=PermissionError("verrouillé")):
            failures = copy_installation(self.src, self.base / "target")
        self.assertTrue(failures)
        self.assertTrue(real)

    def test_missing_template_is_an_explicit_error(self):
        manager = TerminalManager(self.base / "inst2", None, FakeInspector())
        with self.assertRaises(TerminalError):
            manager.ensure_instance(1)


class DedicatedTerminalTests(CloneTestCase):
    def setUp(self):
        super().setUp()
        self.dedicated = make_install(self.base, "FTMO_MT5", with_data=False)

    def test_a_valid_distinct_path_is_used_directly_without_cloning(self):
        exe = self.manager.ensure_instance(1, str(self.dedicated / "terminal64.exe"))
        self.assertEqual(exe, self.dedicated / "terminal64.exe")
        self.assertFalse(self.manager.instance_dir(1).exists())  # rien copié dans AppData

    def test_the_default_terminal_path_is_cloned_not_used(self):
        for hint in (str(self.src / "terminal64.exe"), str(self.src), f'"{self.src / "terminal64.exe"}"'):
            exe = self.manager.ensure_instance(1, hint)
            self.assertTrue(self.manager.owns(exe), hint)

    def test_the_user_attached_default_path_is_cloned(self):
        manager = TerminalManager(self.base / "inst3", None, FakeInspector())
        with mock.patch.object(terminals_module, "TEMPLATE_TERMINAL", self.src / "terminal64.exe"):
            exe = manager.ensure_instance(1, str(self.src / "terminal64.exe"))
        self.assertTrue(manager.owns(exe))

    def test_a_folder_path_quotes_and_variables_are_understood(self):
        with mock.patch.dict("os.environ", {"SB_MT5": str(self.dedicated)}):
            self.assertEqual(clean_terminal_path("%SB_MT5%"), self.dedicated / "terminal64.exe")
        self.assertEqual(clean_terminal_path(f'  "{self.dedicated}"  '), self.dedicated / "terminal64.exe")
        self.assertIsNone(clean_terminal_path(self.base / "absent"))
        self.assertIsNone(clean_terminal_path(""))
        self.assertIsNone(clean_terminal_path(None))

    def test_an_invalid_path_falls_back_to_a_clone(self):
        exe = self.manager.ensure_instance(1, str(self.base / "absent" / "terminal64.exe"))
        self.assertTrue(self.manager.owns(exe))

    def test_the_dedicated_folder_is_never_modified_by_the_bot(self):
        before = self.names(self.dedicated)
        self.manager.ensure_instance(1, str(self.dedicated / "terminal64.exe"))
        self.manager.remove_unused(())
        self.assertEqual(self.names(self.dedicated), before)

    def test_two_accounts_never_share_one_dedicated_terminal(self):
        hint = str(self.dedicated / "terminal64.exe")
        first = self.manager.ensure_instance(1, hint)
        with self.assertLogs("v2.brokers.mt5.terminals", level="WARNING"):
            second = self.manager.ensure_instance(2, hint)
        self.assertEqual(first, self.dedicated / "terminal64.exe")
        self.assertTrue(self.manager.owns(second))

    def test_an_unwritable_folder_falls_back_to_a_clone(self):
        with mock.patch.object(terminals_module, "is_writable_dir", return_value=False):
            with self.assertLogs("v2.brokers.mt5.terminals", level="WARNING"):
                exe = self.manager.ensure_instance(1, str(self.dedicated / "terminal64.exe"))
        self.assertTrue(self.manager.owns(exe))

    def test_a_dedicated_terminal_is_never_killed_by_the_cleanup(self):
        self.manager.ensure_instance(1, str(self.dedicated / "terminal64.exe"))
        inspector = self.manager._inspector
        inspector.processes.append(terminals_module.TerminalProcess(55, self.dedicated / "terminal64.exe"))
        self.assertEqual(self.manager.kill_instance(1), 0)
        self.assertEqual(self.manager.cleanup_stale(()), [])
        self.assertEqual(len(inspector.processes), 1)

    def test_cold_start_is_judged_on_the_dedicated_terminal_itself(self):
        hint = str(self.dedicated / "terminal64.exe")
        self.assertTrue(self.manager.is_cold_start(1, hint))
        (self.dedicated / "config").mkdir(exist_ok=True)
        (self.dedicated / "config" / "accounts.dat").write_bytes(b"x")
        self.assertFalse(self.manager.is_cold_start(1, hint))

    def test_writable_probe_leaves_no_trace(self):
        self.assertTrue(is_writable_dir(self.dedicated))
        self.assertFalse((self.dedicated / ".signalbot_write_test").exists())
        self.assertFalse(is_writable_dir(self.base / "absent"))


class InitializeKwargsTests(unittest.TestCase):
    def test_arguments_match_the_v1_call_exactly(self):
        account = make_account(100000002, server=" FTMO-Server2 ", password="pw")
        kwargs = initialize_kwargs(account, r'"C:\Users\x\inst\100000002\terminal64.exe"', 30000)
        self.assertEqual(kwargs, {
            "login": 100000002, "password": "pw", "server": "FTMO-Server2", "timeout": 30000,
            "path": r"C:\Users\x\inst\100000002\terminal64.exe", "portable": True,
        })
        self.assertIsInstance(kwargs["login"], int)
        self.assertIs(kwargs["portable"], True)

    def test_the_path_is_normalised(self):
        kwargs = initialize_kwargs(make_account(1), "C:/inst/1/../1/terminal64.exe", 30000)
        self.assertEqual(kwargs["path"], r"C:\inst\1\terminal64.exe")


if __name__ == "__main__":
    unittest.main()
