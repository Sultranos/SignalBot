import json
import tempfile
import unittest
from pathlib import Path

from v2.ui.theme import (
    DEFAULT_THEME, EDITABLE_KEYS, PALETTES, THEME_LABELS, ThemeStore, is_valid_hex, merge_palette, resolve_font, shade, text_on,
)


class PaletteTests(unittest.TestCase):
    def test_three_themes_with_picard_as_default(self):
        self.assertEqual(DEFAULT_THEME, "PICARD")
        self.assertEqual(set(PALETTES), {"PICARD", "LCARS", "CYBERPUNK"})
        self.assertEqual(set(THEME_LABELS), set(PALETTES))

    def test_every_palette_has_the_keys_widgets_use(self):
        needed = {"bg", "panel", "accent", "accent_hover", "accent_dim", "text", "alert", "alert_hover", "ok", "warn", "btn",
                  "btn_hover", "btn_text", "input", "textbox", "grid", "nav_active", "on_accent", "on_alert", "radius",
                  "btn_radius", "border", "font", "logs"}
        for name in PALETTES:
            palette = merge_palette(name, {})
            self.assertTrue(needed <= set(palette), name)
            self.assertTrue({"btn_border", "btn_hover_text", "bright_blue"} <= set(palette), name)
            self.assertEqual(set(palette["logs"]), {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})

    def test_hex_validation_helpers(self):
        self.assertTrue(is_valid_hex("#aBc123"))
        for bad in ("abc123", "#abc", "#gggggg", "", "#1234567", None, 12):
            self.assertFalse(is_valid_hex(bad), bad)  # type: ignore[arg-type]

    def test_text_color_follows_the_background_luminance(self):
        self.assertEqual((text_on("#ffffff"), text_on("#000000"), text_on("#ff9900")), ("#000000", "#ffffff", "#000000"))

    def test_shade_never_overflows(self):
        self.assertEqual(shade("#808080", 2.0), "#ffffff")
        self.assertEqual(shade("#ffffff", 0.5), "#7f7f7f")

    def test_custom_accent_updates_derived_colors(self):
        merged = merge_palette("PICARD", {"accent": "#ff0000"})
        self.assertEqual((merged["accent"], merged["nav_active"], merged["btn_border"]), ("#ff0000", "#ff0000", "#ff0000"))
        self.assertEqual(merged["accent_hover"], shade("#ff0000", 1.25))
        self.assertEqual(PALETTES["PICARD"]["accent"], "#37a6d1")  # la palette officielle n'est jamais modifiée

    def test_custom_background_flows_into_panels_that_shared_it(self):
        merged = merge_palette("LCARS", {"bg": "#101010"})
        self.assertEqual((merged["panel"], merged["input"]), ("#101010", "#101010"))
        self.assertEqual(merge_palette("PICARD", {"bg": "#101010"})["panel"], PALETTES["PICARD"]["panel"])

    def test_font_resolution_uses_fallbacks_only_when_needed(self):
        picard = PALETTES["PICARD"]
        self.assertEqual(resolve_font(picard, {"antonio", "arial"}), "Antonio")
        self.assertEqual(resolve_font(picard, {"trebuchet ms"}), "Trebuchet MS")
        self.assertEqual(resolve_font(picard, set()), "Trebuchet MS")
        self.assertEqual(resolve_font(PALETTES["LCARS"], set()), "Trebuchet MS")
        self.assertEqual(resolve_font(picard, None), "Antonio")


class ThemeStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "data" / "custom_themes.json"
        self.store = ThemeStore(self.path)

    def test_missing_file_means_official_colors(self):
        theme = self.store.build("PICARD")
        self.assertEqual((theme.name, theme["accent"]), ("PICARD", "#37a6d1"))

    def test_save_load_and_apply_custom_colors(self):
        self.store.save("picard", {"accent": "#AA00BB", "bg": "#111111"})
        self.assertEqual(self.store.load(), {"PICARD": {"accent": "#aa00bb", "bg": "#111111"}})
        self.assertEqual(self.store.build("PICARD")["accent"], "#aa00bb")
        self.assertEqual(self.store.build("LCARS")["accent"], "#ff9900")  # les autres thèmes ne sont pas touchés

    def test_invalid_colors_are_refused_and_nothing_is_written(self):
        with self.assertRaises(ValueError) as ctx:
            self.store.save("PICARD", {"accent": "red", "btn": "#123456"})
        self.assertIn("accent", str(ctx.exception))
        self.assertFalse(self.path.exists())

    def test_unknown_keys_are_ignored(self):
        self.store.save("PICARD", {"accent": "#112233", "font": "#ffffff", "evil": "#000000"})
        self.assertEqual(self.store.load()["PICARD"], {"accent": "#112233"})

    def test_reset_restores_the_official_theme(self):
        self.store.save("PICARD", {"accent": "#112233"})
        self.store.reset("PICARD")
        self.store.reset("PICARD")  # idempotent
        self.assertEqual(self.store.build("PICARD")["accent"], "#37a6d1")

    def test_corrupt_or_malicious_file_never_blocks_startup(self):
        self.path.parent.mkdir(parents=True)
        for content in ("{not json", "[1, 2]", json.dumps({"PICARD": {"accent": "javascript:alert(1)", "btn": 5}}), json.dumps({"PICARD": "x"})):
            self.path.write_text(content, encoding="utf-8")
            with self.assertLogs("v2.ui.theme", level="ERROR") if content == "{not json" else _nullcontext():
                self.assertEqual(self.store.build("PICARD")["accent"], "#37a6d1")

    def test_unknown_theme_name_falls_back_to_picard(self):
        self.assertEqual(self.store.build("nope").name, "PICARD")

    def test_editable_keys_are_the_five_user_facing_colors(self):
        self.assertEqual([k for k, _ in EDITABLE_KEYS], ["accent", "btn", "alert", "ok", "bg"])

    def test_status_style(self):
        picard, cyber = self.store.build("PICARD"), self.store.build("CYBERPUNK")
        self.assertEqual(picard.status_style(False)["text"], "SYS-ONLINE")
        self.assertEqual(cyber.status_style(False)["fg_color"], cyber["ok"])
        alert = picard.status_style(True, "ERROR")
        self.assertEqual((alert["text"], alert["fg_color"]), ("RED ALERT // ERROR LOG", picard["alert"]))
        self.assertEqual(picard.status_style(True)["text"], "RED ALERT // CRITICAL LOG")

    def test_theme_flags(self):
        self.assertEqual([(self.store.build(n).lcars, self.store.build(n).picard) for n in ("PICARD", "LCARS", "CYBERPUNK")],
                         [(True, True), (True, False), (False, False)])

    def test_installed_fonts_callable_is_only_used_when_a_theme_has_fallbacks(self):
        calls = []
        self.store.build("LCARS", lambda: calls.append(1) or set())
        self.assertEqual(calls, [])
        self.store.build("PICARD", lambda: calls.append(1) or {"antonio"})
        self.assertEqual(len(calls), 1)


class _nullcontext:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


if __name__ == "__main__":
    unittest.main()
