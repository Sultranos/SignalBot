import dataclasses
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from v2.config import settings as settings_module
from v2.config.profiles import (
    AccountValidationError, clamp_to_profile, default_profile, get_profile, infer_live, validate_account,
)
from v2.config.settings import ConfigError, Settings, find_env_file
from v2.core.models import AccountConfig, RiskMode
from v2.tests.fakes import make_account


class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        s = Settings.load(env={})
        self.assertIs(s.trading.risk_mode, RiskMode.STANDARD)
        self.assertAlmostEqual(s.trading.fixed_trade_risk_pct, 3.0)
        self.assertEqual((s.trading.deviation, s.trading.safe_zone_ratio, s.mt5_timeout_ms), (30, 0.75, 30000))
        self.assertEqual((s.trading.layer_delay_2_s, s.trading.layer_delay_3_s), (120.0, 240.0))
        self.assertEqual(s.ui_theme, "PICARD")
        self.assertEqual(s.base_terminal, r"C:\Program Files\MetaTrader 5\terminal64.exe")

    def test_v1_env_keys_and_units_are_understood(self):
        s = Settings.load(env={
            "RISK_MODE": "FIXED_PER_TRADE", "FIXED_TRADE_RISK_PCT": "0.02", "DEFAULT_DEVIATION": "30",
            "SAFE_ZONE_PCT": "0.6", "SNIPER_WAIT_S": "5", "UI_THEME": "picard", "MT5_PATH": '"C:\\MT5\\terminal64.exe"',
        })
        self.assertIs(s.trading.risk_mode, RiskMode.ENGAGED)
        self.assertAlmostEqual(s.trading.fixed_trade_risk_pct, 2.0)  # fraction V1 -> pourcentage V2
        self.assertEqual((s.trading.deviation, s.trading.safe_zone_ratio, s.trading.sniper_wait_s), (30, 0.6, 5.0))
        self.assertEqual((s.ui_theme, s.base_terminal), ("PICARD", "C:\\MT5\\terminal64.exe"))

    def test_risk_mode_aliases(self):
        for raw in ("SPLIT", "standard", " Standard "):
            self.assertIs(Settings.load(env={"RISK_MODE": raw}).trading.risk_mode, RiskMode.STANDARD)
        for raw in ("FIXED_PER_TRADE", "engaged", "ENGAGÉ"):
            self.assertIs(Settings.load(env={"RISK_MODE": raw}).trading.risk_mode, RiskMode.ENGAGED)

    def test_invalid_values_are_reported_all_at_once_not_silently_defaulted(self):
        with self.assertRaises(ConfigError) as ctx:
            Settings.load(env={"DEFAULT_DEVIATION": "abc", "SAFE_ZONE_PCT": "2", "RISK_MODE": "foo",
                               "MT5_TIMEOUT_MS": "10", "SYMBOL_MAP_JSON": "{bad"})
        text = " | ".join(ctx.exception.problems)
        for expected in ("DEFAULT_DEVIATION", "SAFE_ZONE_PCT", "RISK_MODE", "MT5_TIMEOUT_MS", "SYMBOL_MAP_JSON"):
            self.assertIn(expected, text)
        self.assertGreaterEqual(len(ctx.exception.problems), 5)

    def test_nan_and_out_of_range_values_are_rejected(self):
        for env in ({"SNIPER_WAIT_S": "nan"}, {"FIXED_TRADE_RISK_PCT": "1.5"}, {"FIXED_TRADE_RISK_PCT": "0"},
                    {"SAFE_ZONE_RETRACEMENT_POINTS": "-1"}, {"LAYER_DELAY_2_S": "-5"}, {"SNIPER_ZONE_PCT": "0"}):
            with self.assertRaises(ConfigError, msg=env):
                Settings.load(env=env)

    def test_telegram_settings(self):
        s = Settings.load(env={"TELEGRAM_API_ID": "123", "TELEGRAM_API_HASH": " abc ", "TELEGRAM_CHANNEL_ID": "-1001234"})
        self.assertEqual((s.telegram.api_id, s.telegram.api_hash, s.telegram.channel), (123, "abc", -1001234))
        self.assertEqual(s.telegram.missing(), [])
        self.assertNotIn("abc", repr(s.telegram))  # le hash n'apparaît jamais dans les logs
        self.assertEqual(Settings.load(env={}).telegram.missing(),
                         ["TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_CHANNEL_ID"])
        self.assertEqual(Settings.load(env={"TELEGRAM_CHANNEL_ID": "Ben, Gold Trader"}).telegram.channel, "Ben, Gold Trader")

    def test_symbol_overrides_are_read_only(self):
        s = Settings.load(env={"SYMBOL_MAP_JSON": '{"SILVER": "XAGUSD.m"}'})
        self.assertEqual(dict(s.symbol_overrides), {"SILVER": "XAGUSD.m"})
        with self.assertRaises(TypeError):
            s.symbol_overrides["X"] = "Y"  # type: ignore[index]

    def test_settings_are_immutable_and_with_trading_returns_a_new_object(self):
        s = Settings.load(env={})
        with self.assertRaises(dataclasses.FrozenInstanceError):
            s.mt5_timeout_ms = 1  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            s.trading.deviation = 1  # type: ignore[misc]
        engaged = s.with_trading(risk_mode=RiskMode.ENGAGED, fixed_trade_risk_pct=1.5)
        self.assertIs(engaged.trading.risk_mode, RiskMode.ENGAGED)
        self.assertIs(s.trading.risk_mode, RiskMode.STANDARD)
        with self.assertRaises(ConfigError):
            s.with_trading(fixed_trade_risk_pct=150)

    def test_loading_never_touches_the_process_environment(self):
        before = dict(os.environ)
        Settings.load(env={"RISK_MODE": "ENGAGED", "SOMETHING_NEW": "1"})
        self.assertEqual(dict(os.environ), before)

    def test_db_path_lives_in_data_dir(self):
        self.assertEqual(Settings.load(env={}).db_path.name, "signalbot_v2.db")
        self.assertEqual(Settings.load(env={}).db_path.parent.name, "data")


class EnvFileTests(unittest.TestCase):
    def test_v2_env_has_priority_then_repo_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, v2 = Path(tmp), Path(tmp) / "v2"
            v2.mkdir()
            with mock.patch.object(settings_module, "V2_DIR", v2):
                self.assertIsNone(find_env_file(root))
                (root / ".env").write_text("RISK_MODE=SPLIT\n", encoding="utf-8")
                self.assertEqual(find_env_file(root), root / ".env")
                (v2 / ".env").write_text("RISK_MODE=ENGAGED\n", encoding="utf-8")
                self.assertEqual(find_env_file(root), v2 / ".env")

    def test_env_file_is_read_and_process_env_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, v2 = Path(tmp), Path(tmp) / "v2"
            v2.mkdir()
            (root / ".env").write_text("RISK_MODE=ENGAGED\nDEFAULT_DEVIATION=33\n", encoding="utf-8")
            with mock.patch.object(settings_module, "V2_DIR", v2), mock.patch.dict(os.environ, {"DEFAULT_DEVIATION": "44"}, clear=True):
                s = Settings.load(root=root)
                self.assertEqual(s.env_file, root / ".env")
                self.assertIs(s.trading.risk_mode, RiskMode.ENGAGED)
                self.assertEqual(s.trading.deviation, 44)
                self.assertNotIn("RISK_MODE", os.environ)


class AccountConfigTests(unittest.TestCase):
    RAW = dict(login="123", name="x", server=" FTMO-Server ", live=True, profile="ftmo_challenge",
               max_daily_drawdown_pct="4,5", max_risk_per_trade_pct=3, password="secret")

    def test_from_mapping_coerces_types(self):
        account = AccountConfig.from_mapping(self.RAW)
        self.assertEqual((account.login, account.server, account.max_daily_drawdown_pct, account.magic_number),
                         (123, "FTMO-Server", 4.5, 123456))
        self.assertIsInstance(account.login, int)

    def test_password_is_not_in_repr(self):
        self.assertNotIn("secret", repr(AccountConfig.from_mapping(self.RAW)))

    def test_live_flag_is_mandatory_and_boolean(self):
        raw = dict(self.RAW)
        raw.pop("live")
        with self.assertRaises(ValueError):
            AccountConfig.from_mapping(raw)
        for bad in ("yes", 1, None):
            with self.assertRaises(ValueError, msg=bad):
                AccountConfig.from_mapping({**self.RAW, "live": bad})

    def test_invalid_types_are_rejected(self):
        for field, bad in (("login", True), ("login", "abc"), ("login", 1.5), ("login", -1), ("server", ""),
                           ("max_daily_drawdown_pct", "x"), ("max_risk_per_trade_pct", float("nan")),
                           ("magic_number", "abc")):
            with self.assertRaises(ValueError, msg=(field, bad)):
                AccountConfig.from_mapping({**self.RAW, field: bad})

    def test_badge(self):
        self.assertEqual(make_account(live=True).badge, "[LIVE]")
        self.assertEqual(make_account(live=False).badge, "[DEMO]")


class ProfileTests(unittest.TestCase):
    def test_live_default_caps(self):
        for name in ("ftmo_challenge", "ftmo_funded"):
            profile = get_profile(name)
            self.assertEqual((profile.max_daily_drawdown_pct, profile.max_risk_per_trade_pct, profile.live_allowed), (4.5, 3.0, True))
        self.assertFalse(get_profile("demo").live_allowed)

    def test_valid_accounts(self):
        self.assertEqual(validate_account(make_account(live=True)), [])
        self.assertEqual(validate_account(make_account(live=False)), [])
        self.assertEqual(validate_account(make_account(live=True, profile="ftmo_funded", server="FTMO-Server2")), [])

    def test_live_account_cannot_use_demo_profile_or_demo_server(self):
        self.assertTrue(validate_account(make_account(live=True, profile="demo", server="FTMO-Server")))
        self.assertTrue(validate_account(make_account(live=True, server="FTMO-Demo")))

    def test_limits_above_profile_caps_are_blocked(self):
        self.assertIn("drawdown", " ".join(validate_account(make_account(live=True, dd=4.6))))
        self.assertIn("risque", " ".join(validate_account(make_account(live=True, risk=3.01))))
        self.assertEqual(validate_account(make_account(live=True, dd=4.5, risk=3.0)), [])
        self.assertTrue(validate_account(make_account(live=False, dd=10.0)))

    def test_non_positive_limits_are_blocked(self):
        self.assertTrue(validate_account(make_account(live=True, dd=0)))
        self.assertTrue(validate_account(make_account(live=True, risk=-1)))

    def test_ftmo_profile_requires_an_ftmo_server_name(self):
        for server in ("FTMO-Server", "FTMO-Server2", "FTMO-Server3", "FTMO-Demo", "ftmo-server"):
            self.assertEqual(validate_account(make_account(live=server != "FTMO-Demo", server=server,
                                                           profile="ftmo_challenge" if server != "FTMO-Demo" else "demo")), [], server)
        self.assertTrue(validate_account(make_account(live=True, server="Exness-Real")))

    def test_personal_live_profile_accepts_non_ftmo_real_accounts(self):
        profile = get_profile("personal_live")
        self.assertEqual((profile.max_daily_drawdown_pct, profile.max_risk_per_trade_pct, profile.live_allowed), (4.5, 3.0, True))
        self.assertEqual(validate_account(make_account(live=True, server="Exness-Real", profile="personal_live")), [])

    def test_personal_live_keeps_the_strict_live_caps_and_still_refuses_demo_servers(self):
        self.assertTrue(validate_account(make_account(live=True, server="Exness-Real", profile="personal_live", dd=5.0)))
        self.assertTrue(validate_account(make_account(live=True, server="Exness-Real", profile="personal_live", risk=3.5)))
        self.assertTrue(validate_account(make_account(live=True, server="Broker-Demo", profile="personal_live")))

    def test_unknown_profile(self):
        self.assertIn("profil inconnu", validate_account(make_account(profile="nope"))[0])
        with self.assertRaises(AccountValidationError):
            get_profile("nope")

    def test_clamp_never_raises_limits(self):
        clamped, changes = clamp_to_profile(make_account(live=True, dd=9.99, risk=3.0))
        self.assertEqual((clamped.max_daily_drawdown_pct, clamped.max_risk_per_trade_pct), (4.5, 3.0))
        self.assertEqual(len(changes), 1)
        untouched, none = clamp_to_profile(make_account(live=True, dd=2.0, risk=1.0))
        self.assertEqual((untouched.max_daily_drawdown_pct, untouched.max_risk_per_trade_pct, none), (2.0, 1.0, []))

    def test_live_inference_is_cautious(self):
        self.assertTrue(infer_live("FTMO-Server3"))
        self.assertTrue(infer_live("Unknown-Broker"))
        self.assertFalse(infer_live("MetaQuotes-Demo"))
        self.assertEqual((default_profile(True, "FTMO-Server3"), default_profile(True, "Exness-Real"), default_profile(False)),
                         ("ftmo_challenge", "personal_live", "demo"))


if __name__ == "__main__":
    unittest.main()
