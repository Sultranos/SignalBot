import json
import unittest
from pathlib import Path

from v2.tests.ui_harness import UiTestCase, find_all


class SettingsTests(UiTestCase):
    def section(self, key):
        self.app.navigate("settings", key)
        cls = {"risk": "RiskSection", "telegram": "TelegramSection", "appearance": "AppearanceSection"}[key]
        return next(w for w in find_all(self.app.pages["settings"], object) if type(w).__name__ == cls)

    @property
    def env_path(self):
        return Path(self.tmp.name) / ".env"

    def test_risk_section_writes_the_env_file_and_reloads_without_importlib(self):
        section = self.section("risk")
        section.mode_var.set("FIXED_PER_TRADE")
        section.risk_entry.delete(0, "end")
        section.risk_entry.insert(0, "2")
        section.save()
        env = self.env_path.read_text(encoding="utf-8")
        self.assertIn("RISK_MODE='FIXED_PER_TRADE'", env)
        self.assertIn("FIXED_TRADE_RISK_PCT='0.02'", env)  # fraction : clé et unité compatibles V1
        self.assertEqual(len(self.reloads), 1)

    def test_risk_section_refuses_invalid_percentages(self):
        section = self.section("risk")
        for bad in ("abc", "0", "100", "-3"):
            section.risk_entry.delete(0, "end")
            section.risk_entry.insert(0, bad)
            section.save()
            self.assertIn("invalide", str(section.message.cget("text")).lower(), bad)
        self.assertFalse(self.env_path.exists())

    def test_risk_preview_shows_the_automatic_cap_per_profile(self):
        section = self.section("risk")
        section.mode_var.set("FIXED_PER_TRADE")
        section.risk_entry.delete(0, "end")
        section.risk_entry.insert(0, "3")
        section.refresh_preview()
        preview = str(section.preview.cget("text")).upper()
        self.assertIn("[LIVE] STEP 1", preview)
        self.assertIn("1.00% × 3 POSITIONS = 3.00% AU TOTAL", preview)  # 3 % fixe réduit au plafond du live
        self.assertIn("RÉDUIT : PLAFOND 3%", preview)
        self.assertIn("[DEMO] DEMO BETA", preview)
        section.mode_var.set("SPLIT")
        section.refresh_preview()
        self.assertIn("STANDARD", str(section.preview.cget("text")).upper())

    def test_telegram_section_saves_credentials_and_symbol_mapping(self):
        section = self.section("telegram")
        for key, value in (("TELEGRAM_API_ID", "12345"), ("TELEGRAM_API_HASH", "abcdef"), ("TELEGRAM_CHANNEL_ID", "-1001")):
            section.entries[key].delete(0, "end")
            section.entries[key].insert(0, value)
        section.add_row("SILVER", "XAGUSD.m")
        section.save()
        env = self.env_path.read_text(encoding="utf-8")
        self.assertIn("TELEGRAM_API_ID='12345'", env)
        self.assertIn("TELEGRAM_API_HASH='abcdef'", env)
        self.assertEqual(json.loads(env.split("SYMBOL_MAP_JSON=")[1].splitlines()[0].strip("'")), {"SILVER": "XAGUSD.m"})

    def test_blank_api_hash_keeps_the_existing_one(self):
        self.env_path.write_text('TELEGRAM_API_HASH="keepme"\n', encoding="utf-8")
        self.section("telegram").save()
        self.assertIn("keepme", self.env_path.read_text(encoding="utf-8"))

    def test_incomplete_symbol_mapping_is_refused(self):
        section = self.section("telegram")
        section.add_row("SILVER", "")
        section.save()
        self.assertIn("requis", str(section.message.cget("text")).lower())
        self.assertFalse(self.env_path.exists())

    def test_appearance_section_saves_custom_colors_and_rebuilds(self):
        section = self.section("appearance")
        section.entries["accent"].delete(0, "end")
        section.entries["accent"].insert(0, "#aa00bb")
        section.save_colors()
        self.pump(0.2)
        self.assertEqual(self.app.theme["accent"], "#aa00bb")
        self.assertEqual(json.loads((Path(self.tmp.name) / "custom_themes.json").read_text())["PICARD"]["accent"], "#aa00bb")

    def test_appearance_section_refuses_invalid_hex(self):
        section = self.section("appearance")
        section.entries["accent"].delete(0, "end")
        section.entries["accent"].insert(0, "not-a-color")
        section.save_colors()
        self.assertIn("accent", str(section.message.cget("text")).lower())
        self.assertEqual(self.app.theme["accent"], "#37a6d1")

    def test_theme_choice_is_persisted(self):
        section = self.section("appearance")
        section.theme_var.set("LCARS OFFICIAL")
        section.apply_theme()
        self.pump(0.2)
        self.assertEqual(self.app.theme.name, "LCARS")
        self.assertIn("UI_THEME='LCARS'", self.env_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
