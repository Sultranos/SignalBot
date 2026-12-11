"""Mises à jour dans l'interface : vérification au démarrage, boîte de dialogue, bouton manuel dans Réglages."""
import dataclasses
import threading
import unittest
from unittest import mock

import v2.app as app_module
from v2 import __version__
from v2.core.updater import UpdateInfo
from v2.tests.fakes import make_trade
from v2.tests.ui_harness import UiTestCase, find_all, texts_of
from v2.ui.app import UPDATE_CHECK_DELAY_MS, AppDeps
from v2.ui.background import percent, run_in_background
from v2.ui.widgets.update_dialog import UpdateDialog

NEW = UpdateInfo(True, "2.2.0", "2.3.0", "- Nouveauté A\n- Correctif B", "SignalBotV2_Setup_2.3.0.exe",
                 "https://github.com/Sultranos/SignalBot/releases/download/v2.3.0/SignalBotV2_Setup_2.3.0.exe",
                 "https://github.com/Sultranos/SignalBot/releases/tag/v2.3.0")
CURRENT = UpdateInfo(False, "2.2.0", "2.2.0")


class UpdateUiCase(UiTestCase):
    def setUp(self):
        super().setUp()
        self.installs = []

    def fake_install(self, outcome="browser", progress=((50, 100), (100, 100))):
        def install(info, report, on_before_exit=None):
            self.installs.append((info, on_before_exit))
            for done, total in progress:
                report(done, total)
            return outcome

        self.app.deps.install_update = install

    def execution(self):
        self.app.navigate("settings", "execution")
        return next(w for w in find_all(self.app.pages["settings"], object) if type(w).__name__ == "ExecutionSection")

    def text(self, label):
        return str(label.cget("text")).casefold()

    def wait_text(self, section, fragment):
        return self.wait_until(lambda: self.pump(0.03) or fragment.casefold() in self.text(section.update_message))

    def dialogs(self):
        return [w for w in self.app.winfo_children() if isinstance(w, UpdateDialog)]


class BackgroundHelperTests(UpdateUiCase):
    def test_work_runs_off_the_tk_thread_and_the_result_comes_back_in_tk(self):
        seen = {}
        main = threading.get_ident()

        def work(progress):
            seen["worker"] = threading.get_ident()
            progress(1, 4)
            return "ok"

        results, steps = [], []
        thread = run_in_background(self.app, work, lambda value, error: results.append((value, error, threading.get_ident())),
                                   lambda done, total: steps.append((done, total)))
        self.assertTrue(thread.daemon)
        self.assertTrue(self.wait_until(lambda: self.pump(0.03) or results))
        self.assertEqual((results[0][:2], steps), (("ok", None), [(1, 4)]))
        self.assertEqual((results[0][2], seen["worker"] != main), (main, True))

    def test_an_exception_is_handed_back_not_lost(self):
        results = []

        def boom(progress):
            raise RuntimeError("offline")

        run_in_background(self.app, boom, lambda value, error: results.append((value, error)))
        self.assertTrue(self.wait_until(lambda: self.pump(0.03) or results))
        self.assertIsNone(results[0][0])
        self.assertEqual(str(results[0][1]), "offline")

    def test_percent_is_bounded_and_safe_without_a_total(self):
        self.assertEqual((percent(50, 200), percent(5, 0), percent(300, 100)), (25, 0, 100))


class StartupCheckTests(UpdateUiCase):
    def test_the_check_is_opt_in_and_delayed_by_three_seconds(self):
        self.assertFalse(AppDeps.__dataclass_fields__["auto_update_check"].default)  # jamais de réseau dans les tests
        self.assertEqual(UPDATE_CHECK_DELAY_MS, 3000)

    def test_the_composition_root_enables_the_automatic_check(self):
        captured = []
        with mock.patch.object(app_module.Settings, "load", return_value=mock.MagicMock()), \
                mock.patch.object(app_module, "compose", return_value=mock.MagicMock()), \
                mock.patch("v2.ui.app.App", lambda deps: captured.append(deps) or mock.MagicMock()), \
                mock.patch.object(app_module.multiprocessing, "freeze_support"):
            app_module.main()
        self.assertTrue(captured[0].auto_update_check)

    def test_an_available_update_opens_the_dialog_with_version_notes_and_both_buttons(self):
        self.app.deps.check_update = lambda: NEW
        self.app._start_update_check()
        dialog = self.wait_for_dialog(UpdateDialog)
        self.assertIsNotNone(dialog)
        shown = " ".join(texts_of(dialog)).casefold()
        self.assertIn("v2.2.0  →  v2.3.0".casefold(), shown)
        self.assertIn("mettre à jour maintenant", shown)
        self.assertIn("plus tard", shown)
        self.assertIn("Nouveauté A", dialog.notes.get("1.0", "end"))

    def test_long_release_notes_are_truncated(self):
        self.app._on_update_checked(dataclasses.replace(NEW, release_notes="x" * 10_000), None)
        notes = self.dialogs()[0].notes.get("1.0", "end")
        self.assertLess(len(notes), 3100)
        self.assertIn("[…]", notes)

    def test_up_to_date_offline_and_crashes_stay_silent(self):
        cases = (
            (CURRENT, None, "à jour"),
            (UpdateInfo(current_version="2.2.0", error="réseau indisponible (offline)"), None, "réseau indisponible"),
        )
        for info, error, fragment in cases:
            with self.assertLogs("v2.ui.app", level="INFO") as logs:
                self.app._on_update_checked(info, error)
            self.assertIn(fragment, " ".join(logs.output))
            self.assertEqual(self.dialogs(), [])
        with self.assertLogs("v2.ui.app", level="DEBUG") as logs:
            self.app._on_update_checked(None, RuntimeError("boom"))
        self.assertEqual(self.dialogs(), [])
        self.assertTrue(logs.output[0].startswith("DEBUG"))

    def test_no_dialog_is_shown_while_trades_are_tracked(self):
        self.storage.trades.add(make_trade(account_login=111))
        with self.assertLogs("v2.ui.app", level="INFO") as logs:
            self.app._on_update_checked(NEW, None)
        self.assertEqual(self.dialogs(), [])
        self.assertIn("trades", " ".join(logs.output))

    def test_later_closes_the_dialog_without_installing(self):
        self.fake_install()
        self.app._on_update_checked(NEW, None)
        dialog = self.dialogs()[0]
        dialog.later_button.invoke()
        self.pump(0.05)
        self.assertEqual((self.dialogs(), self.installs), ([], []))

    def test_update_now_downloads_with_progress_and_asks_the_app_to_shut_down_cleanly(self):
        self.fake_install(outcome="installer")
        self.app._on_update_checked(NEW, None)
        dialog = self.dialogs()[0]
        dialog.update_button.invoke()
        self.assertTrue(self.wait_until(lambda: self.pump(0.03) or "installation" in self.text(dialog.status)))
        info, on_before_exit = self.installs[0]
        self.assertIs(info, NEW)
        self.assertIs(on_before_exit, self.app.deps.on_quit)  # arrêt propre du runtime avant os._exit

    def test_a_failed_update_is_explained_and_can_be_retried(self):
        def failing(info, report, on_before_exit=None):
            raise RuntimeError("téléchargement impossible : offline")

        self.app.deps.install_update = failing
        self.app._on_update_checked(NEW, None)
        dialog = self.dialogs()[0]
        dialog.update_button.invoke()
        self.assertTrue(self.wait_until(lambda: self.pump(0.03) or "impossible" in self.text(dialog.status)))
        self.assertEqual(str(dialog.update_button.cget("state")), "normal")


class ManualButtonTests(UpdateUiCase):
    def test_the_section_shows_the_current_version_and_the_button(self):
        shown = " ".join(texts_of(self.execution())).casefold()
        self.assertIn(f"version actuelle : v{__version__}".casefold(), shown)
        self.assertIn("vérifier les mises à jour".casefold(), shown)

    def test_up_to_date_is_reported_immediately(self):
        self.app.deps.check_update = lambda: CURRENT
        section = self.execution()
        section.update_button.invoke()
        self.assertTrue(self.wait_text(section, "à jour"))
        self.assertIn("v2.2.0", self.text(section.update_message))

    def test_network_errors_and_crashes_are_shown_without_any_popup(self):
        section = self.execution()
        self.app.deps.check_update = lambda: UpdateInfo(current_version="2.2.0", error="réseau indisponible (offline)")
        section.update_button.invoke()
        self.assertTrue(self.wait_text(section, "réseau indisponible"))

        def crash():
            raise RuntimeError("kaboom")

        self.app.deps.check_update = crash
        section.update_button.invoke()
        self.assertTrue(self.wait_text(section, "kaboom"))
        self.assertEqual(str(section.update_button.cget("state")), "normal")

    def test_confirmed_update_shows_the_percentage_then_the_outcome(self):
        gate = threading.Event()

        def install(info, report, on_before_exit=None):
            report(25, 100)
            gate.wait(5)
            return "installer"

        self.app.deps.check_update, self.app.deps.install_update = (lambda: NEW), install
        section = self.execution()
        with mock.patch("v2.ui.pages.settings_execution.messagebox.askyesno", return_value=True) as ask:
            section.update_button.invoke()
            self.assertTrue(self.wait_text(section, "25 %"))
        self.assertIn("v2.3.0", ask.call_args.args[1])
        self.assertEqual(str(section.update_button.cget("state")), "disabled")
        gate.set()
        self.assertTrue(self.wait_text(section, "installation en cours"))
        self.assertEqual(str(section.update_button.cget("state")), "normal")

    def test_from_sources_the_release_page_is_opened(self):
        self.fake_install(outcome="browser")
        self.app.deps.check_update = lambda: NEW
        section = self.execution()
        with mock.patch("v2.ui.pages.settings_execution.messagebox.askyesno", return_value=True):
            section.update_button.invoke()
            self.assertTrue(self.wait_text(section, "navigateur"))

    def test_declining_keeps_the_application_running(self):
        self.fake_install()
        self.app.deps.check_update = lambda: NEW
        section = self.execution()
        with mock.patch("v2.ui.pages.settings_execution.messagebox.askyesno", return_value=False):
            section.update_button.invoke()
            self.assertTrue(self.wait_text(section, "v2.3.0 disponible"))
        self.assertEqual(self.installs, [])

    def test_tracked_trades_block_the_installation_with_an_explanation(self):
        self.storage.trades.add(make_trade(account_login=111))
        self.fake_install()
        self.app.deps.check_update = lambda: NEW
        section = self.execution()
        with mock.patch("v2.ui.pages.settings_execution.messagebox.askyesno") as ask:
            section.update_button.invoke()
            self.assertTrue(self.wait_text(section, "trades suivis"))
        ask.assert_not_called()
        self.assertEqual(self.installs, [])

    def test_a_failed_download_is_reported(self):
        def failing(info, report, on_before_exit=None):
            raise RuntimeError("téléchargement impossible : offline")

        self.app.deps.check_update, self.app.deps.install_update = (lambda: NEW), failing
        section = self.execution()
        with mock.patch("v2.ui.pages.settings_execution.messagebox.askyesno", return_value=True):
            section.update_button.invoke()
            self.assertTrue(self.wait_text(section, "mise à jour impossible"))


if __name__ == "__main__":
    unittest.main()
