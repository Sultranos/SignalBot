import dataclasses
import json
import logging
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from dotenv import dotenv_values

import v2.app as app_module
from v2 import build
from v2.config.envfile import update_env_file
from v2.config.settings import ConfigError, Settings
from v2.core import events as ev
from v2.storage import SqliteSecretStore
from v2.tests.fakes import FakeBroker

TELEGRAM_ENV = {"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "h", "TELEGRAM_CHANNEL_ID": "-100"}
LEGACY = [
    {"name": "step 1", "login": 111, "password": "pw1", "server": "FTMO-Server3", "enabled": True,
     "max_daily_drawdown_pct": 9.99, "max_risk_per_trade": 0.04},
    {"name": "Demo Beta", "login": 222, "password": "pw2", "server": "MetaQuotes-Demo", "enabled": True,
     "max_daily_drawdown_pct": 9.99, "max_risk_per_trade": 0.0499},
]


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class ComposeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.settings = dataclasses.replace(
            Settings.load(env=TELEGRAM_ENV), data_dir=self.base / "data", log_dir=self.base / "logs", env_file=self.base / ".env")
        # jamais le vrai Gestionnaire d'identifiants ni l'accounts.json du dépôt
        for patcher in (mock.patch.object(app_module, "default_secret_store", lambda db: SqliteSecretStore(db)),
                        mock.patch.object(app_module, "legacy_accounts_file", lambda: None)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.brokers: list[FakeBroker] = []

    def broker_factory(self, _settings):
        broker = FakeBroker([])
        self.brokers.append(broker)
        return broker

    def compose(self, **kw):
        kw.setdefault("attach_root_logging", False)
        comp = app_module.compose(self.settings, broker_factory=self.broker_factory, **kw)
        closed = []
        original = comp.close

        def close_once():
            if not closed:
                closed.append(1)
                original()

        self.addCleanup(close_once)
        comp.close = close_once
        return comp

    def write_legacy(self, data=LEGACY):
        path = self.base / "accounts.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path


class CompositionTests(ComposeTestCase):
    def test_everything_is_wired_and_the_database_is_created_in_the_data_dir(self):
        comp = self.compose()
        self.assertTrue((self.base / "data" / "signalbot_v2.db").is_file())
        self.assertIs(comp.runtime.engine._storage, comp.storage)
        self.assertIs(comp.controller.runtime, comp.runtime)
        self.assertEqual((comp.paths.log_dir, comp.paths.data_dir, comp.paths.env_file),
                         (self.base / "logs", self.base / "data", self.base / ".env"))
        self.assertEqual(comp.theme_store.path, self.base / "data" / "custom_themes.json")
        self.assertEqual(comp.storage.accounts.count(), 0)

    def test_without_a_legacy_file_no_account_is_invented(self):
        self.assertEqual(self.compose().storage.accounts.list(), [])

    def test_legacy_accounts_are_imported_once_with_the_live_account_first(self):
        legacy = self.write_legacy()
        before = legacy.read_bytes()
        with self.assertLogs("v2.storage.accounts", level="WARNING"):  # limites ramenées au plafond du profil
            comp = self.compose(legacy_file=legacy)
        accounts = comp.storage.accounts.list()
        self.assertEqual([(a.name, a.badge) for a in accounts], [("step 1", "[LIVE]"), ("Demo Beta", "[DEMO]")])
        self.assertEqual(legacy.read_bytes(), before)  # le fichier V1 n'est jamais modifié
        comp.close()
        again = self.compose(legacy_file=legacy)
        self.assertEqual(again.storage.accounts.count(), 2)  # pas de second import

    def test_orders_published_on_the_bus_reach_the_audit_journal_with_signal_and_account(self):
        comp = self.compose()
        comp.bus.publish(ev.OrderResultEvent(signal_id="sig-42", login=111, account="step 1", label="TP1", ok=True,
                                             ticket=777, lots=0.21, price=2000.1, retcode=10009, message=""))
        audit = self.base / "logs" / "orders_audit.jsonl"
        self.assertTrue(wait_for(lambda: audit.is_file() and "sig-42" in audit.read_text(encoding="utf-8")))
        record = json.loads(audit.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual((record["signal_id"], record["login"], record["ticket"], record["retcode"]), ("sig-42", 111, 777, 10009))

    def test_close_shuts_the_broker_down_and_releases_the_database(self):
        comp = self.compose()
        comp.close()
        self.assertTrue(self.brokers[0].shut_down)
        with self.assertRaises(Exception):
            comp.storage.accounts.count()

    def test_root_logging_is_attached_then_fully_removed_on_close(self):
        root = logging.getLogger()
        before = list(root.handlers)
        comp = self.compose(attach_root_logging=True)
        self.assertGreater(len(root.handlers), len(before))
        logging.getLogger("v2.test").error("erreur de test")
        self.assertEqual(comp.log_queue.get(timeout=2)[0], "ERROR")
        self.assertTrue((self.base / "logs" / "signalbot.log").is_file())
        comp.close()
        self.assertEqual(root.handlers, before)


class ReloadSettingsTests(ComposeTestCase):
    def test_a_valid_reload_updates_the_runtime_and_the_current_settings(self):
        comp = self.compose()
        fresh = dataclasses.replace(self.settings, ui_theme="LCARS")
        with mock.patch.object(Settings, "load", return_value=fresh), mock.patch.object(comp.runtime, "apply_settings") as apply:
            result, error = comp.reload_settings()
        self.assertEqual((result.ui_theme, error), ("LCARS", None))
        self.assertEqual(comp.current_settings().ui_theme, "LCARS")
        apply.assert_called_once_with(fresh)

    def test_an_invalid_env_keeps_the_previous_settings_and_reports_the_problem(self):
        comp = self.compose()
        with mock.patch.object(Settings, "load", side_effect=ConfigError(["RISK_MODE invalide"])):
            result, error = comp.reload_settings()
        self.assertIs(result, self.settings)
        self.assertIn("RISK_MODE", error)
        self.assertIs(comp.current_settings(), self.settings)

    def test_reload_reads_the_env_file_written_by_the_ui_without_importlib(self):
        comp = self.compose()
        update_env_file(self.base / ".env", {**TELEGRAM_ENV, "RISK_MODE": "FIXED_PER_TRADE", "FIXED_TRADE_RISK_PCT": "0.02"})
        values = dotenv_values(self.base / ".env")
        fresh = Settings.load(env=values)
        with mock.patch.object(Settings, "load", return_value=fresh):
            result, error = comp.reload_settings()
        self.assertIsNone(error)
        self.assertEqual((result.trading.risk_mode.name, result.trading.fixed_trade_risk_pct), ("ENGAGED", 2.0))
        self.assertEqual(comp.runtime.engine._params, fresh.trading)


class LegacyFileLookupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def touch(self, *parts):
        path = self.root.joinpath(*parts, "accounts.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[]", encoding="utf-8")
        return path

    def test_development_layout_uses_the_repo_root(self):
        (self.root / "v2").mkdir()
        self.assertIsNone(app_module.legacy_accounts_file(self.root / "v2", frozen=False))
        expected = self.touch()
        self.assertEqual(app_module.legacy_accounts_file(self.root / "v2", frozen=False), expected)

    def test_a_file_next_to_v2_wins_over_the_repo_root(self):
        self.touch()
        beside = self.touch("v2")
        self.assertEqual(app_module.legacy_accounts_file(self.root / "v2", frozen=False), beside)

    def test_frozen_layout_reaches_the_repo_root_but_never_reads_the_dist_folder(self):
        exe_dir = self.root / "dist" / "SignalBotV2"
        exe_dir.mkdir(parents=True)
        self.touch("dist")  # vieux fichier oublié dans dist/ : ne doit jamais être importé
        self.assertIsNone(app_module.legacy_accounts_file(exe_dir, frozen=True))
        expected = self.touch()
        self.assertEqual(app_module.legacy_accounts_file(exe_dir, frozen=True), expected)

    def test_frozen_file_next_to_the_executable_comes_first(self):
        exe_dir = self.root / "dist" / "SignalBotV2"
        self.touch()
        beside = self.touch("dist", "SignalBotV2")
        self.assertEqual(app_module.legacy_accounts_file(exe_dir, frozen=True), beside)

    def test_never_looks_above_the_repo_root(self):
        project = self.root / "work" / "TradingBot"
        (project / "v2").mkdir(parents=True)
        self.touch()  # fichier sans rapport, deux niveaux au-dessus de v2/
        self.assertIsNone(app_module.legacy_accounts_file(project / "v2", frozen=False))


class DefaultBrokerTests(unittest.TestCase):
    def test_builds_the_mt5_broker_without_connecting_or_importing_metatrader(self):
        import sys
        loaded_before = "MetaTrader5" in sys.modules
        broker = app_module.default_broker(Settings.load(env=TELEGRAM_ENV))
        try:
            self.assertEqual(type(broker).__name__, "Mt5Broker")
            self.assertEqual("MetaTrader5" in sys.modules, loaded_before)
        finally:
            broker.shutdown()


class MainTests(unittest.TestCase):
    def test_an_invalid_configuration_stops_before_anything_is_built(self):
        with mock.patch.object(app_module.Settings, "load", side_effect=ConfigError(["TELEGRAM_API_ID invalide"])), \
                mock.patch.object(app_module, "_fatal", return_value=2) as fatal, \
                mock.patch.object(app_module, "compose") as compose:
            self.assertEqual(app_module.main(), 2)
        self.assertIn("TELEGRAM_API_ID", fatal.call_args.args[0])
        compose.assert_not_called()

    def run_main(self, app_factory):
        comp = mock.MagicMock()
        with mock.patch.object(app_module.Settings, "load", return_value=mock.MagicMock()), \
                mock.patch.object(app_module, "compose", return_value=comp), \
                mock.patch("v2.ui.app.App", app_factory), \
                mock.patch.object(app_module.multiprocessing, "freeze_support") as freeze:
            result = None
            try:
                result = app_module.main()
            finally:
                self.freeze = freeze
        return comp, result

    def test_starts_the_background_tasks_then_the_window_and_returns_zero(self):
        window = mock.MagicMock()
        comp, result = self.run_main(lambda deps: window)
        self.assertEqual(result, 0)
        self.freeze.assert_called_once()  # indispensable pour les workers `spawn` de l'exécutable gelé
        comp.runtime.start_background.assert_called_once()
        window.mainloop.assert_called_once()

    def test_a_crash_of_the_window_releases_everything_and_propagates(self):
        def explode(deps):
            raise RuntimeError("Tk indisponible")

        comp = mock.MagicMock()
        with mock.patch.object(app_module.Settings, "load", return_value=mock.MagicMock()), \
                mock.patch.object(app_module, "compose", return_value=comp), \
                mock.patch("v2.ui.app.App", explode), \
                mock.patch.object(app_module.multiprocessing, "freeze_support"), \
                self.assertLogs("v2.app", level="ERROR"), self.assertRaises(RuntimeError):
            app_module.main()
        comp.close.assert_called_once()


class EnvFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "sub" / ".env"

    def test_creates_the_file_and_its_parent(self):
        update_env_file(self.path, {"A": "1"})
        self.assertEqual(dotenv_values(self.path), {"A": "1"})

    def test_updates_keeps_unknown_lines_and_removes_blank_values(self):
        self.path.parent.mkdir()
        self.path.write_text("# commentaire\nKEEP=yes\nA=old\nGONE=1\n", encoding="utf-8")
        update_env_file(self.path, {"A": "new", "GONE": "", "B": None, "C": "x y"})
        self.assertEqual(dotenv_values(self.path), {"KEEP": "yes", "A": "new", "C": "x y"})
        self.assertIn("# commentaire", self.path.read_text(encoding="utf-8"))

    def test_json_values_round_trip(self):
        mapping = json.dumps({"SILVER": "XAGUSD.m"})
        update_env_file(self.path, {"SYMBOL_MAP_JSON": mapping})
        self.assertEqual(json.loads(dotenv_values(self.path)["SYMBOL_MAP_JSON"]), {"SILVER": "XAGUSD.m"})

    def test_the_written_file_is_loadable_by_settings(self):
        update_env_file(self.path, {**TELEGRAM_ENV, "RISK_MODE": "SPLIT", "UI_THEME": "cyberpunk"})
        settings = Settings.load(env=dotenv_values(self.path))
        self.assertEqual((settings.ui_theme, settings.telegram.api_id, settings.telegram.channel), ("CYBERPUNK", 1, -100))


class BuildCommandTests(unittest.TestCase):
    def setUp(self):
        self.root = Path("C:/proj")
        self.cmd = build.build_command(self.root, "python.exe")

    def pairs(self, flag):
        return [self.cmd[i + 1] for i, part in enumerate(self.cmd) if part == flag]

    def test_compiles_v2_app_into_its_own_folder_mode_windowed_executable(self):
        self.assertEqual(self.cmd[:3], ["python.exe", "-m", "PyInstaller"])
        self.assertIn("--windowed", self.cmd)
        self.assertEqual(self.pairs("--name"), ["SignalBotV2"])
        self.assertEqual(self.cmd[-1], str(self.root / "build" / "stage" / "v2" / "app.py"))
        self.assertEqual(self.pairs("--distpath"), [str(self.root / "dist")])
        self.assertEqual(self.pairs("--paths"), [str(self.root / "build" / "stage")])

    def test_only_writes_inside_its_own_dist_and_build_folders(self):
        self.assertEqual(self.pairs("--workpath"), [str(self.root / "build" / "pyinstaller")])
        self.assertEqual(self.pairs("--specpath"), [str(self.root / "build" / "pyinstaller")])

    def test_bundles_every_runtime_dependency_and_subpackage(self):
        for package in ("customtkinter", "matplotlib", "MetaTrader5", "keyring", "PIL", "numpy"):
            self.assertIn(package, self.pairs("--collect-all"))
        self.assertEqual(set(self.pairs("--collect-submodules")), {"telethon", "v2"})
        for hidden in ("MetaTrader5", "dotenv", "keyring.backends.Windows"):
            self.assertIn(hidden, self.pairs("--hidden-import"))

    def test_tests_are_not_shipped(self):
        self.assertIn("v2.tests", self.pairs("--exclude-module"))


class StageSourcesTests(unittest.TestCase):
    def test_the_stage_copy_is_named_v2_and_never_contains_local_data_or_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "SignalBot"  # racine d'un dépôt autonome : pas de dossier `v2`
            for relative in ("app.py", "core/models.py", ".env.example", ".env", "accounts.json", "data/x.db",
                             "logs/a.jsonl", "tests/t.py", "build/old.txt", "dist/x.exe", "mt5_instances/1/a", "s.session"):
                path = project / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x", encoding="utf-8")
            stage = build.stage_sources(project)
            copied = {p.relative_to(stage / "v2").as_posix() for p in (stage / "v2").rglob("*") if p.is_file()}
        self.assertEqual(copied, {"app.py", "core/models.py", ".env.example"})
        self.assertEqual(stage, project / "build" / "stage")


if __name__ == "__main__":
    unittest.main()
