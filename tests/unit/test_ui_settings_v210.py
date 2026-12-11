"""Réglages 2.1.0 : filtres Telegram et section Exécution & Système (validation, persistance `.env`, rechargement)."""
import unittest
from unittest import mock

from dotenv import dotenv_values

from v2.config.settings import Settings
from v2.tests.fakes import make_trade
from v2.tests.ui_harness import UiTestCase, find_all

CLASSES = {"telegram": "TelegramSection", "execution": "ExecutionSection"}


class NewSettingsUiTests(UiTestCase):
    def section(self, key):
        self.app.navigate("settings", key)
        return next(w for w in find_all(self.app.pages["settings"], object) if type(w).__name__ == CLASSES[key])

    @property
    def env_path(self):
        return self.base / ".env"

    def env(self):
        return dotenv_values(self.env_path)

    @staticmethod
    def fill(entry, value):
        entry.delete(0, "end")
        entry.insert(0, value)

    def message(self, section):
        return str(section.message.cget("text")).casefold()  # le thème Picard affiche les libellés en majuscules


class TelegramFilterFieldsTests(NewSettingsUiTests):
    def test_filters_are_saved_in_the_env_and_read_back_by_settings(self):
        section = self.section("telegram")
        self.fill(section.filter_entries["ALLOWED_SENDERS"], " John Trader , @desk ,, 12345")
        self.fill(section.filter_entries["IGNORED_KEYWORDS"], "RECAP, BILAN,PROMO,ANNULE")
        self.fill(section.filter_entries["MAX_SIGNAL_AGE_SEC"], "300")
        section.save()
        env = self.env()
        self.assertEqual((env["ALLOWED_SENDERS"], env["IGNORED_KEYWORDS"], env["MAX_SIGNAL_AGE_SEC"]),
                         ("John Trader,@desk,12345", "RECAP,BILAN,PROMO,ANNULE", "300"))
        filters = Settings.load(env=env).filters
        self.assertEqual((filters.allowed_senders, filters.ignored_keywords, filters.max_signal_age_s),
                         (("John Trader", "@desk", "12345"), ("RECAP", "BILAN", "PROMO", "ANNULE"), 300))
        self.assertEqual(len(self.reloads), 1)  # appliqué à chaud

    def test_the_fields_show_the_current_values_and_the_help_texts(self):
        section = self.section("telegram")
        self.assertEqual(section.filter_entries["MAX_SIGNAL_AGE_SEC"].get(), "120")
        texts = []
        for widget in find_all(section, object):
            try:
                texts.append(str(widget.cget("text")))
            except Exception:  # widgets sans option `text`
                pass
        texts = " ".join(texts).casefold()
        self.assertIn("Vide = tous les expéditeurs du canal".casefold(), texts)
        self.assertIn("Mots-clés ignorés".casefold(), texts)

    def test_emptying_the_lists_removes_the_keys(self):
        self.env_path.write_text("ALLOWED_SENDERS='john'\nIGNORED_KEYWORDS='PROMO'\n", encoding="utf-8")
        section = self.section("telegram")
        self.fill(section.filter_entries["ALLOWED_SENDERS"], "")
        self.fill(section.filter_entries["IGNORED_KEYWORDS"], "  ")
        section.save()
        self.assertNotIn("ALLOWED_SENDERS", self.env())
        self.assertNotIn("IGNORED_KEYWORDS", self.env())

    def test_an_invalid_age_is_refused_with_a_clear_message(self):
        section = self.section("telegram")
        for bad in ("abc", "5", "3601", "", "-1"):
            self.fill(section.filter_entries["MAX_SIGNAL_AGE_SEC"], bad)
            section.save()
            self.assertIn("10 à 3600", self.message(section), bad)
        self.assertFalse(self.env_path.exists())

    def test_the_mt5_path_moved_to_the_system_section(self):
        self.assertNotIn("MT5_PATH", self.section("telegram").entries)


class ExecutionSectionTests(NewSettingsUiTests):
    def valid(self, section):
        terminal = self.base / "terminal64.exe"
        terminal.write_bytes(b"EXE")
        section.be_var.set(False)
        self.fill(section.be_offset, "2,5")
        self.fill(section.deviation, "45")
        section.hours_var.set(True)
        self.fill(section.hours, "7:30-22:00")
        self.fill(section.spread, "35")
        self.fill(section.path, str(terminal))
        self.fill(section.magic, "202600")
        return terminal

    def test_the_section_shows_the_current_defaults(self):
        section = self.section("execution")
        self.assertEqual((section.be_var.get(), section.be_offset.get(), section.deviation.get()), (True, "1", "30"))
        self.assertEqual((section.hours_var.get(), section.hours.get(), section.spread.get()), (False, "08:00-21:00", "0"))
        self.assertEqual((section.path.get(), section.magic.get()), (r"C:\Program Files\MetaTrader 5\terminal64.exe", "123456"))

    def test_save_validates_persists_and_reloads_the_runtime(self):
        section = self.section("execution")
        terminal = self.valid(section)
        section.save()
        self.assertEqual(self.message(section), "Réglages enregistrés et appliqués".casefold())
        env = self.env()
        self.assertEqual({k: env[k] for k in ("BE_AUTO_ENABLED", "BE_OFFSET_PIPS", "MAX_DEVIATION_POINTS", "TRADING_HOURS_ENABLED",
                                              "TRADING_HOURS_RANGE", "MAX_SPREAD_POINTS", "MT5_MAGIC_NUMBER")},
                         {"BE_AUTO_ENABLED": "false", "BE_OFFSET_PIPS": "2.5", "MAX_DEVIATION_POINTS": "45",
                          "TRADING_HOURS_ENABLED": "true", "TRADING_HOURS_RANGE": "07:30-22:00", "MAX_SPREAD_POINTS": "35",
                          "MT5_MAGIC_NUMBER": "202600"})
        self.assertEqual(env["MT5_DEFAULT_PATH"], str(terminal))
        loaded = Settings.load(env=env)
        t = loaded.trading
        self.assertEqual((t.be_auto_enabled, t.be_offset_pips, t.deviation, t.trading_hours_enabled, t.trading_hours_range,
                          t.max_spread_points), (False, 2.5, 45, True, "07:30-22:00", 35))
        self.assertEqual((loaded.base_terminal, loaded.mt5_magic_number), (str(terminal), 202600))
        self.assertEqual(len(self.reloads), 1)

    def test_legacy_keys_are_replaced_by_the_new_ones(self):
        self.env_path.write_text("MT5_PATH='C:/old/terminal64.exe'\nDEFAULT_DEVIATION='25'\nKEEP='yes'\n", encoding="utf-8")
        section = self.section("execution")
        self.valid(section)
        section.save()
        env = self.env()
        self.assertNotIn("MT5_PATH", env)
        self.assertNotIn("DEFAULT_DEVIATION", env)
        self.assertEqual(env["KEEP"], "yes")

    def test_invalid_inputs_are_refused_with_a_message_and_nothing_is_written(self):
        section = self.section("execution")
        self.valid(section)
        cases = (
            (section.hours, "25:00-26:00", "Plage horaire invalide"), (section.hours, "08h-21h", "Plage horaire invalide"),
            (section.be_offset, "abc", "Offset Break-Even invalide"), (section.be_offset, "-1", "Offset Break-Even invalide"),
            (section.deviation, "x", "Slippage max invalide"), (section.spread, "-5", "Spread max invalide"),
            (section.spread, "1.5", "Spread max invalide"), (section.magic, "0", "Magic Number invalide"),
            (section.magic, "abc", "Magic Number invalide"), (section.path, str(self.base / "absent.exe"), "introuvable"),
        )
        for entry, bad, expected in cases:
            self.valid(section)
            self.fill(entry, bad)
            section.save()
            self.assertIn(expected.casefold(), self.message(section), bad)
            self.assertFalse(self.env_path.exists(), bad)
        self.assertEqual(self.reloads, [])

    def test_an_empty_path_restores_the_default_terminal(self):
        section = self.section("execution")
        self.fill(section.path, "")
        section.save()
        self.assertNotIn("MT5_DEFAULT_PATH", self.env())

    def test_browse_fills_the_path_and_cancel_keeps_it(self):
        section = self.section("execution")
        with mock.patch("v2.ui.pages.settings_execution.filedialog.askopenfilename", return_value=str(self.base / "x" / "terminal64.exe")) as ask:
            section.browse()
        ask.assert_called_once()
        self.assertTrue(section.path.get().endswith("terminal64.exe") and "x" in section.path.get())
        before = section.path.get()
        with mock.patch("v2.ui.pages.settings_execution.filedialog.askopenfilename", return_value=""):
            section.browse()
        self.assertEqual(section.path.get(), before)

    def test_the_magic_number_cannot_change_while_trades_are_tracked(self):
        self.storage.trades.add(make_trade(account_login=111))
        section = self.section("execution")
        self.fill(section.magic, "999")
        section.save()
        self.assertIn("trades sont suivis", self.message(section))
        self.assertFalse(self.env_path.exists())
        self.fill(section.magic, "123456")  # inchangé : autorisé
        section.save()
        self.assertEqual(self.env()["MT5_MAGIC_NUMBER"], "123456")


if __name__ == "__main__":
    unittest.main()
