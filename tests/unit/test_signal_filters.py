"""Filtrage Telegram (expéditeurs, mots-clés, âge maximum) et lecture des nouveaux réglages `.env`."""
import logging
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from v2.config.envfile import format_bool, format_list
from v2.config.settings import ConfigError, Settings, SignalFilters, parse_bool, parse_list
from v2.core.events import EventBus
from v2.signals.parser import find_ignored_keyword
from v2.signals.telegram_source import TelegramSource, sender_allowed, sender_identifiers
from v2.tests.fakes import make_account
from v2.tests.unit.test_telegram_source import GOOD, SETTINGS, RecordingEngine

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


def msg(msg_id=1, text=GOOD, *, sender=None, sender_id=None, post_author=None, date=None):
    return SimpleNamespace(id=msg_id, raw_text=text, fwd_from=None, is_reply=False, date=date, sender=sender,
                           sender_id=sender_id, post_author=post_author)


def person(**kw):
    return SimpleNamespace(**kw)


class FilterHelpersTests(unittest.TestCase):
    def test_keywords_are_case_insensitive_and_return_the_matching_word(self):
        self.assertEqual(find_ignored_keyword("Voici le RECAP de la semaine", ["BILAN", "recap"]), "recap")
        self.assertIsNone(find_ignored_keyword(GOOD, ["RECAP", "PROMO"]))
        self.assertIsNone(find_ignored_keyword(GOOD, []))
        self.assertIsNone(find_ignored_keyword(GOOD, ["", "  "]))

    def test_an_empty_allow_list_accepts_everyone(self):
        self.assertTrue(sender_allowed(set(), []))
        self.assertTrue(sender_allowed({"bob"}, [" "]))

    def test_identities_match_by_name_username_or_id_ignoring_case(self):
        ids = {"john trader", "johntrader", "12345"}
        for allowed in ("JOHN TRADER", "@JohnTrader", "12345"):
            self.assertTrue(sender_allowed(ids, [allowed]), allowed)
        self.assertFalse(sender_allowed(ids, ["someone else"]))
        self.assertFalse(sender_allowed(set(), ["john"]))

    def test_channel_ids_match_with_or_without_the_100_prefix(self):
        self.assertTrue(sender_allowed({"1234567890"}, ["-1001234567890"]))
        self.assertTrue(sender_allowed({"1234567890"}, ["1234567890"]))


class SenderIdentifierTests(unittest.IsolatedAsyncioTestCase):
    async def test_collects_id_signature_username_and_display_name(self):
        sender = person(id=77, username="JohnTrader", first_name="John", last_name="Trader", title=None)
        found = await sender_identifiers(msg(sender=sender, sender_id=77, post_author="Desk A"))
        self.assertEqual(found, {"77", "desk a", "johntrader", "john trader"})

    async def test_sender_is_fetched_lazily_when_not_cached(self):
        async def get_sender():
            return person(id=5, username="lazy")

        message = SimpleNamespace(id=1, sender=None, sender_id=5, post_author=None, get_sender=get_sender)
        self.assertEqual(await sender_identifiers(message), {"5", "lazy"})

    async def test_unreadable_sender_gives_no_identity(self):
        async def broken():
            raise RuntimeError("offline")

        self.assertEqual(await sender_identifiers(SimpleNamespace(id=1, get_sender=broken)), set())


class SourceFilteringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = RecordingEngine()
        self.filters = SignalFilters()
        self.bus = EventBus()
        self.source = TelegramSource(SETTINGS, self.engine, lambda: [make_account(1)], self.bus, session_path="s",
                                     clock=lambda: NOW.timestamp(), filters=lambda: self.filters)

    async def test_without_filters_every_sender_is_accepted(self):
        await self.source.handle_message(msg(1))
        self.assertEqual(len(self.engine.signals), 1)

    async def test_only_allowed_senders_reach_the_engine(self):
        self.filters = SignalFilters(allowed_senders=("@JohnTrader", "9001"))
        with self.assertLogs("v2.signals.telegram_source", level="INFO") as logs:
            await self.source.handle_message(msg(1, sender=person(username="stranger", first_name="Eve")))
            await self.source.handle_message(msg(2, sender=person(username="johntrader")))
            await self.source.handle_message(msg(3, sender_id=9001))
            await self.source.handle_message(msg(4))  # expéditeur inconnu : refusé dès qu'une liste est définie
        self.assertEqual([s.message_id for s, _, _ in self.engine.signals], [2, 3])
        self.assertEqual(sum("[FILTRE] Message ignoré : expéditeur non autorisé" in line for line in logs.output), 2)

    async def test_sender_filter_also_protects_stop_loss_updates(self):
        self.filters = SignalFilters(allowed_senders=("boss",))
        await self.source.handle_message(msg(1, "move SL to 2005", sender=person(username="intruder")))
        self.assertEqual(self.engine.updates, [])
        await self.source.handle_message(msg(2, "move SL to 2005", sender=person(username="Boss")))
        self.assertEqual(len(self.engine.updates), 1)

    async def test_ignored_keywords_reject_immediately_with_a_clear_log(self):
        self.filters = SignalFilters(ignored_keywords=("RECAP", "promo"))
        with self.assertLogs("v2.signals.telegram_source", level="INFO") as logs:
            await self.source.handle_message(msg(1, GOOD + " (recap du jour)"))
            await self.source.handle_message(msg(2, "PROMO " + GOOD))
            await self.source.handle_message(msg(3))
        self.assertEqual([s.message_id for s, _, _ in self.engine.signals], [3])
        self.assertTrue(any("[FILTRE] Message ignoré : mot-clé ignoré 'RECAP'" in line for line in logs.output))

    async def test_filters_are_read_again_for_every_message(self):
        await self.source.handle_message(msg(1))
        self.filters = SignalFilters(ignored_keywords=("GOLD",))  # réglage modifié pendant l'écoute
        await self.source.handle_message(msg(2))
        self.filters = SignalFilters()
        await self.source.handle_message(msg(3))
        self.assertEqual([s.message_id for s, _, _ in self.engine.signals], [1, 3])

    async def test_max_signal_age_is_applied_without_restart(self):
        old = NOW - timedelta(seconds=200)
        self.filters = SignalFilters(max_signal_age_s=120)
        await self.source.handle_message(msg(1, date=old))
        self.filters = SignalFilters(max_signal_age_s=300)  # l'utilisateur allonge la limite
        await self.source.handle_message(msg(2, date=old))
        self.filters = SignalFilters(max_signal_age_s=10)
        await self.source.handle_message(msg(3, date=NOW - timedelta(seconds=30)))
        self.assertEqual([s.message_id for s, _, _ in self.engine.signals], [2])

    async def test_a_filter_failure_never_stops_reception(self):
        def boom():
            raise RuntimeError("settings")

        self.source._filters = boom
        with self.assertLogs("v2.signals.telegram_source", level=logging.ERROR):
            await self.source.handle_message(msg(1))
        self.source._filters = lambda: SignalFilters()
        await self.source.handle_message(msg(2))
        self.assertEqual(len(self.engine.signals), 1)


class NewSettingsTests(unittest.TestCase):
    def test_safe_and_backward_compatible_defaults(self):
        s = Settings.load(env={})
        self.assertEqual(s.filters, SignalFilters((), (), 120))
        t = s.trading
        self.assertEqual((t.be_auto_enabled, t.be_offset_pips, t.deviation), (True, 1.0, 30))
        self.assertEqual((t.trading_hours_enabled, t.trading_hours_range, t.max_spread_points), (False, "08:00-21:00", 0))
        self.assertEqual((s.base_terminal, s.mt5_magic_number), (r"C:\Program Files\MetaTrader 5\terminal64.exe", 123456))

    def test_values_are_parsed_from_the_env(self):
        s = Settings.load(env={
            "ALLOWED_SENDERS": " John , @desk,, 123 ", "IGNORED_KEYWORDS": "RECAP;BILAN\nPROMO", "MAX_SIGNAL_AGE_SEC": "600",
            "BE_AUTO_ENABLED": "false", "BE_OFFSET_PIPS": "2,5", "MAX_DEVIATION_POINTS": "45",
            "TRADING_HOURS_ENABLED": "yes", "TRADING_HOURS_RANGE": "7:30 - 22:00", "MAX_SPREAD_POINTS": "35",
            "MT5_DEFAULT_PATH": '"D:\\MT5\\terminal64.exe"', "MT5_MAGIC_NUMBER": "202600",
        })
        self.assertEqual(s.filters, SignalFilters(("John", "@desk", "123"), ("RECAP", "BILAN", "PROMO"), 600))
        t = s.trading
        self.assertEqual((t.be_auto_enabled, t.deviation, t.trading_hours_enabled, t.trading_hours_range, t.max_spread_points),
                         (False, 45, True, "07:30-22:00", 35))
        self.assertAlmostEqual(t.be_offset_pips, 2.5)
        self.assertEqual((s.base_terminal, s.mt5_magic_number), ("D:\\MT5\\terminal64.exe", 202600))

    def test_old_names_are_still_read_and_new_names_win(self):
        old = Settings.load(env={"MT5_PATH": "C:\\old\\terminal64.exe", "DEFAULT_DEVIATION": "25"})
        self.assertEqual((old.base_terminal, old.trading.deviation), ("C:\\old\\terminal64.exe", 25))
        new = Settings.load(env={"MT5_PATH": "C:\\old.exe", "MT5_DEFAULT_PATH": "C:\\new.exe",
                                 "DEFAULT_DEVIATION": "25", "MAX_DEVIATION_POINTS": "40"})
        self.assertEqual((new.base_terminal, new.trading.deviation), ("C:\\new.exe", 40))

    def test_out_of_range_and_malformed_values_are_reported_together(self):
        with self.assertRaises(ConfigError) as ctx:
            Settings.load(env={"MAX_SIGNAL_AGE_SEC": "5", "TRADING_HOURS_RANGE": "25:00-26:00", "BE_AUTO_ENABLED": "maybe",
                               "MAX_SPREAD_POINTS": "-1", "MT5_MAGIC_NUMBER": "0", "BE_OFFSET_PIPS": "-2"})
        problems = " ".join(ctx.exception.problems)
        for key in ("MAX_SIGNAL_AGE_SEC", "TRADING_HOURS_RANGE", "BE_AUTO_ENABLED", "MAX_SPREAD_POINTS", "MT5_MAGIC_NUMBER",
                    "BE_OFFSET_PIPS"):
            self.assertIn(key, problems)

    def test_age_bounds_are_inclusive(self):
        for value in ("10", "3600"):
            self.assertEqual(Settings.load(env={"MAX_SIGNAL_AGE_SEC": value}).filters.max_signal_age_s, int(value))
        for value in ("9", "3601"):
            with self.assertRaises(ConfigError):
                Settings.load(env={"MAX_SIGNAL_AGE_SEC": value})

    def test_parsers_and_env_formatters(self):
        self.assertEqual(parse_list("a, b ,a,,c"), ("a", "b", "c"))
        self.assertEqual((parse_bool("OUI"), parse_bool("0")), (True, False))
        self.assertEqual((format_bool(True), format_bool(False)), ("true", "false"))
        self.assertEqual(format_list(["a", " b ", ""]), "a,b")
        self.assertIsNone(format_list([" ", ""]))


if __name__ == "__main__":
    unittest.main()
