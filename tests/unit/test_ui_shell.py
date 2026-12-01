import threading
import tkinter
import unittest
from unittest import mock

from v2.core import events as ev
from v2.tests.fakes import make_trade
from v2.tests.ui_harness import UiTestCase, find_all
from v2.ui.state import CASCADE_KEYS
from v2.ui.widgets.dialogs import PromptDialog


class HeaderTests(UiTestCase):
    def test_header_is_one_third_tall_with_a_preallocated_4x3_matrix(self):
        header = self.app.header
        self.assertEqual(int(header.cget("height")), 130)
        self.assertEqual(set(header.labels), set(CASCADE_KEYS))
        self.assertEqual(len(header.labels), 12)

    def test_rendering_reuses_the_same_widgets_and_only_touches_changed_labels(self):
        header = self.app.header
        before = {key: id(label) for key, label in header.labels.items()}
        children_before = len(find_all(header, object))
        texts = {key: f"{key} 1" for key in CASCADE_KEYS}
        header.render(texts)
        for i in range(200):
            header.render({**texts, "price": f"GC=F // {2000 + i}"})
        self.assertEqual({key: id(label) for key, label in header.labels.items()}, before)
        self.assertEqual(len(find_all(header, object)), children_before)  # aucune création de widget

    def test_unchanged_texts_cost_nothing(self):
        header = self.app.header
        texts = {key: key for key in CASCADE_KEYS}
        self.assertEqual(header.render(texts), 12)
        self.assertEqual(header.render(texts), 0)
        self.assertEqual(header.render({**texts, "cpu": "CPU // 5%"}), 1)

    def test_market_events_feed_the_cascade(self):
        self.bus.publish(ev.MarketUpdated(symbol="XAUUSD", online=True, price=2345.0, week_high=2400.0, week_low=2200.0, source="Yahoo GC=F"))
        self.poll()
        labels = {k: str(v.cget("text")) for k, v in self.app.header.labels.items()}
        self.assertEqual((labels["price"], labels["high"], labels["low"]), ("GC=F // 2345.00", "W-HIGH // 2400.00", "W-LOW // 2200.00"))
        self.assertEqual(labels["feed"], "YAHOO // ONLINE")
        self.assertEqual(labels["spread"], "SPREAD // ON TRADE")

    def test_accounts_and_tracked_trades_are_counted(self):
        self.poll()
        self.assertEqual(str(self.app.header.labels["accounts"].cget("text")), "MT5 ACCTS // 2 (1 LIVE)")
        self.storage.trades.add(make_trade(account_login=111))
        self.bus.publish(ev.TradeOpened(signal_id="s", login=111, account="step 1", symbol="XAUUSD", ticket_tp1=1))
        self.poll()
        self.assertEqual(str(self.app.header.labels["trades"].cget("text")), "TRACKED // 1")

    def test_start_pause_button_drives_the_runtime(self):
        button = self.app.header.toggle_button
        self.assertIn("START", str(button.cget("text")))
        button.invoke()
        self.assertEqual(self.runtime.calls, ["start"])
        self.poll()
        self.assertIn("PAUSE", str(button.cget("text")))
        self.assertEqual(str(self.app.header.labels["telegram"].cget("text")), "TELEGRAM // LISTENING")
        button.invoke()
        self.assertEqual(self.runtime.calls, ["start", "stop"])

    def test_error_log_raises_the_alert_banner_and_clicking_clears_it(self):
        self.log_queue.put(("ERROR", "12:00:00 [ERROR] x: boom"))
        self.poll()
        self.assertIn("RED ALERT", str(self.app.header.alert_status.cget("text")))
        self.app.header.alert_status._canvas.event_generate("<Button-1>", x=5, y=5)
        self.pump(0.05)
        self.assertIn("SYS-ONLINE", str(self.app.header.alert_status.cget("text")))

    def test_worker_failure_event_raises_the_alert(self):
        self.bus.publish(ev.WorkerFailed(login=1, account="a", error="x"))
        self.poll()
        self.assertIn("ERROR", str(self.app.header.alert_status.cget("text")))


class SidebarTests(UiTestCase):
    def test_submenu_buttons_are_compact(self):
        for key in (("history", "journal"), ("history", "snapshots"), ("settings", "appearance"), ("settings", "telegram"), ("settings", "risk")):
            button = self.app._sub_buttons[key]
            self.assertEqual(int(button.cget("height")), 28, key)
            self.assertEqual(button.cget("font").cget("size"), 10, key)
        line = self.app._sub_buttons[("settings", "risk")].master
        self.assertEqual(line.pack_info()["pady"], 1)

    def test_picard_keeps_the_cyan_side_strip_on_sub_buttons(self):
        line = self.app._sub_buttons[("history", "journal")].master
        strips = [w for w in line.winfo_children() if int(w.cget("width")) == 4]
        self.assertEqual(len(strips), 1)
        self.assertEqual(strips[0].cget("fg_color"), self.app.theme["accent"])

    def test_navigation_shows_one_page_and_its_submenu(self):
        for page in ("history", "logs", "settings", "dashboard"):
            self.app.navigate(page)
            self.pump(0.02)
            visible = [name for name, frame in self.app.pages.items() if frame.winfo_manager()]
            self.assertEqual(visible, [page])
        self.app.navigate("settings", "risk")
        self.assertTrue(self.app._submenus["settings"].winfo_manager())
        self.assertFalse(self.app._submenus["history"].winfo_manager())

    def test_window_size_constraints(self):
        self.assertEqual(tkinter.Wm.wm_minsize(self.app), (1180, 740))
        self.assertTrue(self.app.geometry().startswith("1180x740"))


class FooterTests(UiTestCase):
    def test_close_all_needs_confirmation_then_runs_the_emergency_close(self):
        with mock.patch("v2.ui.app.messagebox.askyesno", return_value=False):
            self.app.close_all_button.invoke()
        self.assertEqual(self.runtime.calls, [])
        with mock.patch("v2.ui.app.messagebox.askyesno", return_value=True):
            self.app.close_all_button.invoke()
        self.assertTrue(self.wait_until(lambda: "close_all" in self.runtime.calls))
        self.assertEqual(self.runtime.calls, ["close_all"])
        self.assertIn("CLOSE ALL", str(self.app.close_all_button.cget("text")).upper())

    def test_button_is_disabled_while_the_emergency_runs_and_restored_after(self):
        self.runtime.emergency_gate = gate = threading.Event()
        with mock.patch("v2.ui.app.messagebox.askyesno", return_value=True):
            self.app.close_all_button.invoke()
        self.assertEqual(str(self.app.close_all_button.cget("state")), "disabled")
        gate.set()
        self.assertTrue(self.wait_until(lambda: not self.controller.emergency_busy))
        self.bus.publish(ev.EmergencyCompleted(closed=1, cancelled=0, failed=0))
        self.poll()
        self.assertEqual(str(self.app.close_all_button.cget("state")), "normal")


class ThemeSwitchTests(UiTestCase):
    def test_every_theme_rebuilds_the_whole_interface_without_losing_the_cascade(self):
        for name in ("LCARS", "CYBERPUNK", "PICARD"):
            self.app._apply_theme(name)
            self.pump(0.05)
            self.assertEqual(self.app.theme.name, name)
            self.assertEqual(len(self.app.header.labels), 12)
            self.assertEqual(int(self.app.header.cget("height")), 130)
            self.assertEqual(set(self.app.pages), {"dashboard", "history", "logs", "settings"})

    def test_current_page_and_section_survive_a_theme_change(self):
        self.app.navigate("settings", "risk")
        self.app._apply_theme("LCARS")
        self.assertEqual((self.app.page, self.app.sections["settings"]), ("settings", "risk"))

    def test_log_history_survives_a_theme_change(self):
        self.log_queue.put(("INFO", "avant le changement"))
        self.app.pages["logs"].poll()
        self.app._apply_theme("CYBERPUNK")
        self.assertIn("avant le changement", self.app.pages["logs"].box.get("1.0", "end"))


class PromptTests(UiTestCase):
    def ask_in_thread(self, func, *args):
        results = []
        thread = threading.Thread(target=lambda: results.append(func(*args)))
        thread.start()
        self.addCleanup(thread.join, 5)
        return results, thread

    def test_telegram_code_request_is_shown_and_answered_from_the_tk_thread(self):
        results, thread = self.ask_in_thread(self.prompts.require, "Code Telegram", "Code ?")
        dialog = self.wait_for_dialog(PromptDialog)
        self.assertIsNotNone(dialog)
        dialog._entry.insert(0, "98765")
        dialog._ok()
        thread.join(5)
        self.assertEqual(results, ["98765"])

    def test_confirmation_prompt_is_answered_with_yes(self):
        results, thread = self.ask_in_thread(self.prompts.confirm, "Signal", "Exécuter ?")
        dialog = self.wait_for_dialog(PromptDialog)
        self.assertIsNotNone(dialog)
        dialog._ok()
        thread.join(5)
        self.assertEqual(results, [True])


class QuitTests(UiTestCase):
    def test_quitting_releases_the_runtime_and_the_prompt_broker(self):
        self.app.quit_app()
        self.assertEqual(self.quit_calls, [1])
        self.assertFalse(self.prompts._attached.is_set())


if __name__ == "__main__":
    unittest.main()
