import threading
import time
import unittest
from unittest import mock

import customtkinter as ctk

from v2.core.models import Candle, OrderKind, OrderRequest, OrderResult, Side
from v2.tests.fakes import make_account
from v2.tests.ui_harness import UiTestCase, find_all, texts_of
from v2.ui.state import MAX_LOG_LINES
from v2.ui.widgets.dialogs import AccountDialog


class DashboardTests(UiTestCase):
    def test_accounts_show_explicit_live_and_demo_badges(self):
        texts = [t.upper() for t in texts_of(self.app.pages["dashboard"])]
        self.assertEqual((texts.count("[LIVE]"), texts.count("[DEMO]")), (1, 1))
        self.assertTrue(any("FTMO CHALLENGE" in t and "DD ≤ 4.5%" in t for t in texts))
        self.assertTrue(any("DÉMO" in t for t in texts))

    def test_live_and_demo_badges_use_alert_and_ok_colors(self):
        page, theme = self.app.pages["dashboard"], self.app.theme
        badges = {str(w.cget("text")): w for w in find_all(page, type(self.app.header.alert_status)) if "[" in str(w.cget("text"))}
        self.assertEqual(badges["[LIVE]"].cget("fg_color"), theme["alert"])
        self.assertEqual(badges["[DEMO]"].cget("fg_color"), theme["ok"])

    def test_save_valid_and_invalid_accounts(self):
        page = self.app.pages["dashboard"]
        self.assertIsNone(page._save_account(make_account(333, live=False, name="nouveau", password="pw"), "pw"))
        self.assertEqual(self.storage.accounts.get(333).name, "nouveau")
        error = page._save_account(make_account(444, live=True, dd=9.0, risk=5.0, password="pw"), "pw")
        self.assertIn("Compte refusé", error)
        self.assertIsNone(self.storage.accounts.get(444))
        self.assertTrue(any("nouveau" in t.lower() for t in texts_of(page)))

    def test_enabling_a_live_account_requires_confirmation(self):
        self.storage.accounts.set_enabled(111, False)
        page = self.app.pages["dashboard"]
        page.refresh()
        var = ctk.BooleanVar(value=True)
        live = self.storage.accounts.get(111)
        with mock.patch("v2.ui.pages.dashboard.messagebox.askyesno", return_value=False) as ask:
            page._toggle(live, var)
        self.assertEqual((ask.call_count, var.get(), self.storage.accounts.get(111).enabled), (1, False, False))
        var.set(True)
        with mock.patch("v2.ui.pages.dashboard.messagebox.askyesno", return_value=True):
            page._toggle(live, var)
        self.assertTrue(self.storage.accounts.get(111).enabled)

    def test_demo_activation_needs_no_confirmation(self):
        page = self.app.pages["dashboard"]
        var = ctk.BooleanVar(value=False)
        with mock.patch("v2.ui.pages.dashboard.messagebox.askyesno") as ask:
            page._toggle(self.storage.accounts.get(222), var)
        self.assertEqual((ask.call_count, self.storage.accounts.get(222).enabled), (0, False))

    def test_reaction_order_can_be_changed(self):
        self.app.pages["dashboard"]._move_up(self.storage.accounts.get(222))
        self.assertEqual([a.login for a in self.storage.accounts.list()], [222, 111])

    def test_every_account_row_has_a_test_mt5_button(self):
        page = self.app.pages["dashboard"]
        self.assertEqual(set(page.test_buttons), {111, 222})
        self.assertEqual([t for t in texts_of(page) if t == "TEST MT5"], ["TEST MT5", "TEST MT5"])

    def test_the_test_button_runs_the_terminal_check_in_the_background_and_is_greyed_meanwhile(self):
        self.runtime.test_gate = gate = threading.Event()
        page = self.app.pages["dashboard"]
        page.test_buttons[222].invoke()
        self.assertTrue(self.wait_until(lambda: "test:222" in self.runtime.calls))
        self.poll()
        button = page.test_buttons[222]
        self.assertEqual((str(button.cget("state")), str(button.cget("text"))), ("disabled", "TEST…"))
        self.assertEqual(str(page.test_buttons[111].cget("state")), "normal")  # les autres comptes restent testables
        gate.set()
        self.assertTrue(self.wait_until(lambda: not self.controller.testing()))
        self.poll()
        self.assertEqual((str(button.cget("state")), str(button.cget("text"))), ("normal", "TEST MT5"))

    def test_a_running_test_survives_a_list_rebuild(self):
        self.runtime.test_gate = gate = threading.Event()
        page = self.app.pages["dashboard"]
        page.test_buttons[111].invoke()
        self.assertTrue(self.wait_until(lambda: "test:111" in self.runtime.calls))
        page.refresh()  # la liste est reconstruite pendant le test
        self.poll()
        self.assertEqual(str(page.test_buttons[111].cget("state")), "disabled")
        gate.set()
        self.assertTrue(self.wait_until(lambda: not self.controller.testing()))

    def test_delete_requires_confirmation(self):
        page = self.app.pages["dashboard"]
        with mock.patch("v2.ui.pages.dashboard.messagebox.askyesno", return_value=False):
            page._delete(self.storage.accounts.get(222))
        self.assertEqual(self.storage.accounts.count(), 2)
        with mock.patch("v2.ui.pages.dashboard.messagebox.askyesno", return_value=True):
            page._delete(self.storage.accounts.get(222))
        self.assertEqual(self.storage.accounts.count(), 1)


class AccountDialogTests(UiTestCase):
    def test_new_account_dialog_validates_and_returns_an_account(self):
        saved = []
        dialog = AccountDialog(self.app, self.app.theme, None, lambda a, p: saved.append((a, p)))
        self.pump(0.05)
        for key, value in (("name", "Perso"), ("login", "555"), ("server", "Broker-Live"), ("password", "secret")):
            dialog.entries[key].insert(0, value)
        dialog.live_var.set(True)
        dialog._live_changed()
        self.assertEqual((dialog.profile_var.get(), str(dialog.badge.cget("text"))), ("personal_live", "[LIVE]"))
        self.assertEqual((dialog.entries["dd"].get(), dialog.entries["risk"].get()), ("4.5", "3.0"))
        dialog._save()
        account, password = saved[0]
        self.assertEqual((account.login, account.live, account.profile, account.max_risk_per_trade_pct, password),
                         (555, True, "personal_live", 3.0, "secret"))

    def test_dialog_blocks_invalid_input_without_calling_the_backend(self):
        saved = []
        dialog = AccountDialog(self.app, self.app.theme, None, lambda a, p: saved.append(a))
        dialog.entries["login"].insert(0, "abc")
        dialog.entries["server"].insert(0, "S")
        dialog._save()
        self.assertEqual(saved, [])
        self.assertIn("login", str(dialog.error.cget("text")).lower())

    def test_backend_refusal_keeps_the_dialog_open_with_the_reason(self):
        dialog = AccountDialog(self.app, self.app.theme, None, lambda a, p: "Compte refusé : test")
        for key, value in (("login", "9"), ("server", "S")):
            dialog.entries[key].insert(0, value)
        dialog._save()
        self.assertTrue(dialog.winfo_exists())
        self.assertIn("refusé", str(dialog.error.cget("text")).lower())

    def test_editing_keeps_the_login_locked_and_the_password_optional(self):
        saved = []
        dialog = AccountDialog(self.app, self.app.theme, self.storage.accounts.get(111), lambda a, p: saved.append((a, p)))
        self.assertEqual(str(dialog.entries["login"].cget("state")), "disabled")
        dialog._save()
        self.assertEqual((saved[0][0].login, saved[0][0].live, saved[0][1]), (111, True, None))


class LogsTests(UiTestCase):
    def test_console_is_capped_at_2000_lines(self):
        logs = self.app.pages["logs"]
        for i in range(2600):
            self.log_queue.put(("INFO", f"ligne {i}"))
        logs.poll(limit=3000)
        self.assertEqual(logs.line_count, MAX_LOG_LINES)
        self.assertEqual(len(self.app.log_buffer), MAX_LOG_LINES)
        content = logs.box.get("1.0", "end")
        self.assertIn("ligne 2599", content)
        self.assertNotIn("ligne 0\n", content)
        self.assertEqual(content.count("\n"), MAX_LOG_LINES + 1)

    def test_polling_is_bounded_per_tick(self):
        logs = self.app.pages["logs"]
        for i in range(500):
            self.log_queue.put(("INFO", str(i)))
        self.assertEqual(len(logs.poll(limit=200)), 200)
        self.assertEqual(self.log_queue.qsize(), 300)

    def test_levels_are_colored_and_clear_works(self):
        logs = self.app.pages["logs"]
        self.log_queue.put(("WARNING", "attention"))
        logs.poll()
        self.assertIn("WARNING", logs.box._textbox.tag_names("1.0"))
        logs.clear()
        self.assertEqual((logs.line_count, len(self.app.log_buffer)), (0, 0))

    def test_open_logs_folder_creates_it(self):
        with mock.patch("v2.ui.pages.logs.os.startfile", create=True) as start:
            self.app.pages["logs"].open_logs_folder()
        self.assertTrue(self.app.deps.paths.log_dir.is_dir())
        start.assert_called_once()


class HistoryTests(UiTestCase):
    def record_order(self, signal_id, login, ticket=777):
        request = OrderRequest("XAUUSD", Side.BUY, OrderKind.MARKET, 0.21, 2000.0, 1990.0, 2010.0, 20, 123)
        self.storage.orders.record(signal_id, login, "TP1", request, OrderResult(True, ticket, 2000.1, 10009))

    def test_journal_lists_signals_orders_and_draws_the_equity_curve(self):
        self.storage.signals.register("telegram:-1:5", "telegram", 5, "BUY GOLD...", time.time())
        self.storage.signals.set_status("telegram:-1:5", "executed", "2 compte(s)")
        self.record_order("telegram:-1:5", 111)
        for i in range(3):
            self.storage.risk.record_equity(111, time.time() + i * 60, 10000 + i * 50, 10000)
        history = self.app.pages["history"]
        history.show_section("journal")
        self.pump(0.2)
        self.assertEqual(len(history.signal_table.get_children()), 1)
        orders = [history.order_table.item(i)["values"] for i in history.order_table.get_children()]
        self.assertEqual((orders[0][1], orders[0][2], str(orders[0][5]), str(orders[0][6])), ("step 1", "TP1", "777", "10009"))
        self.assertTrue(find_all(history.equity_box, object))

    def test_account_filter_limits_the_orders(self):
        self.record_order("s", 111, ticket=1)
        self.record_order("s", 222, ticket=2)
        history = self.app.pages["history"]
        history.account_var.set("[DEMO] Demo Beta #222")
        history._refresh_journal()
        self.assertEqual(len(history.order_table.get_children()), 1)

    def test_empty_journal_is_explicit(self):
        history = self.app.pages["history"]
        history.show_section("journal")
        self.assertTrue(any("aucun point d'équité" in t.lower() for t in texts_of(history.equity_box)))

    def test_snapshots_view_lists_and_draws_a_saved_snapshot(self):
        candles = [Candle(1794700000 + 300 * i, 2000 + i, 2002 + i, 1999 + i, 2001 + i, 10) for i in range(16)]
        path = self.storage.snapshots.save(signal_id="telegram:-1:5", login=111, symbol="XAUUSD", side="BUY", tickets=[1, 2],
                                           entry_price=2000.0, stop_loss=1990.0, take_profits=[2010.0, 2020.0], lots=0.3, candles=candles)
        self.assertIsNotNone(path)
        history = self.app.pages["history"]
        history.show_section("snapshots")
        self.pump(0.1)
        items = history.snapshot_table.get_children()
        self.assertEqual(len(items), 1)
        history.snapshot_table.selection_set(items[0])
        history._select_snapshot()
        self.pump(0.2)
        self.assertTrue(find_all(history.snapshot_box, object))
        self.assertFalse(any("illisible" in t for t in texts_of(history.snapshot_box)))

    def test_snapshots_view_without_data(self):
        history = self.app.pages["history"]
        history.show_section("snapshots")
        self.assertTrue(any("aucun snapshot" in t.lower() for t in texts_of(history.snapshot_box)))


if __name__ == "__main__":
    unittest.main()
