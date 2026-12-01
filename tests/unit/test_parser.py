import unittest

from v2.core.models import Side
from v2.signals.parser import clean_message, parse_signal, parse_sl_update
from v2.signals.symbols import canonical_symbol, normalize, resolve_broker_symbol


class ParseSignalTests(unittest.TestCase):
    def test_exotic_format_from_v1_sample(self):
        text = "Gold Short Zone:4147.2-4157.2\n\nStop: 4161.2\n\nTarget 1: 4143.2\nTarget 2: 4138"
        signal = parse_signal(text, signal_id="a", source="tg", message_id=7).signal
        self.assertEqual(
            (signal.side, signal.symbol, signal.entry_min, signal.entry_max, signal.stop_loss, signal.take_profits),
            (Side.SELL, "XAUUSD", 4147.2, 4157.2, 4161.2, (4143.2, 4138.0)),
        )
        self.assertEqual((signal.signal_id, signal.source, signal.message_id, signal.raw_symbol), ("a", "tg", 7, "GOLD"))

    def test_buy_with_indexed_targets(self):
        signal = parse_signal("BUY GOLD @ 4100-4105 SL 4095 TP1 4110 TP2 4120").signal
        self.assertEqual((signal.side, signal.entry_min, signal.entry_max, signal.take_profits),
                         (Side.BUY, 4100.0, 4105.0, (4110.0, 4120.0)))

    def test_targets_are_sorted_by_index(self):
        signal = parse_signal("BUY GOLD @ 4100 SL 4090 TP2 4120 TP1 4110").signal
        self.assertEqual(signal.take_profits, (4110.0, 4120.0))

    def test_three_targets_and_entry_range_with_label(self):
        signal = parse_signal("LONG BTC ENTRY: 60000 - 60100 STOP LOSS 59500 T1 61000 T2 62000 T3 63000").signal
        self.assertEqual((signal.symbol, signal.take_profits), ("BTCUSD", (61000.0, 62000.0, 63000.0)))

    def test_bare_entry_price_after_symbol(self):
        signal = parse_signal("SELL XAUUSD 4150 SL 4160 TP1 4140").signal
        self.assertEqual((signal.entry_min, signal.entry_max), (4150.0, 4150.0))

    def test_comma_decimals(self):
        signal = parse_signal("BUY XAU @ 4100,5 SL 4090,5 TP1 4120,5").signal
        self.assertEqual((signal.entry_min, signal.stop_loss, signal.take_profits), (4100.5, 4090.5, (4120.5,)))

    def test_regression_tp_without_index_or_colon(self):
        """V1 lisait 'TP 4140' comme index 414 + prix 0 : un SELL valide avec TP nul, donc sans take profit."""
        sell = parse_signal("SELL XAUUSD 4150 SL 4160 TP 4140").signal
        self.assertEqual(sell.take_profits, (4140.0,))
        decimal = parse_signal("SELL GOLD @ 4150 SL 4160 TP 4140.5").signal
        self.assertEqual(decimal.take_profits, (4140.5,))
        buy = parse_signal("BUY GOLD @ 4100 SL 4090 TP 4110")
        self.assertTrue(buy.ok)
        self.assertEqual(buy.signal.take_profits, (4110.0,))
        self.assertEqual(parse_signal("BUY XAU @ 4100,5 SL 4090,5 TP 4120,5").signal.take_profits, (4120.5,))

    def test_no_zero_take_profit_is_ever_produced(self):
        for text in ("SELL GOLD @ 4150 SL 4160 TP 4140", "SELL GOLD @ 4150 SL 4160 TP: 4140", "SELL GOLD 4150 SL 4160 T1 4140"):
            self.assertTrue(all(tp > 0 for tp in parse_signal(text).signal.take_profits), text)

    def test_signal_id_generated_when_missing(self):
        first = parse_signal("BUY GOLD @ 4100 SL 4090 TP1 4110").signal
        second = parse_signal("BUY GOLD @ 4100 SL 4090 TP1 4110").signal
        self.assertTrue(first.signal_id and first.signal_id != second.signal_id)

    def test_rejections(self):
        cases = {
            "hello world": "Action",
            "BUY EURUSD @ 1.1 SL 1.09 TP1 1.12": "Symbole inconnu",
            "BUY GOLD": "Prix d'entrée",
            "BUY GOLD @ 4100 TP1 4120": "Stop Loss",
            "BUY GOLD @ 4100 SL 4090": "Take Profit",
            "BUY GOLD @ 4100 SL 4110 TP1 4120": "BUY: SL",
            "BUY GOLD @ 4100 SL 4090 TP1 4090": "BUY: TP",
            "SELL GOLD @ 4100 SL 4090 TP1 4080": "SELL: SL",
            "SELL GOLD @ 4100 SL 4110 TP1 4120": "SELL: TP",
        }
        for text, expected in cases.items():
            result = parse_signal(text)
            self.assertFalse(result.ok, text)
            self.assertIn(expected, result.error, text)

    def test_empty_and_none_messages(self):
        self.assertFalse(parse_signal("").ok)
        self.assertFalse(parse_signal(None).ok)  # type: ignore[arg-type]

    def test_clean_message(self):
        self.assertEqual(clean_message("SL::  4100\u00a0\n\n  TP:  4110  "), "SL: 4100\nTP: 4110")


class SlUpdateTests(unittest.TestCase):
    def test_move_sl(self):
        update = parse_sl_update("move SL to 4105")
        self.assertEqual((update.new_sl, update.symbol), (4105.0, ""))

    def test_sl_with_symbol(self):
        update = parse_sl_update("SL : 4105 gold")
        self.assertEqual((update.new_sl, update.symbol), (4105.0, "XAUUSD"))

    def test_set_stop_loss(self):
        self.assertEqual(parse_sl_update("set stop loss to 4100").new_sl, 4100.0)

    def test_new_order_or_targets_are_not_sl_updates(self):
        self.assertIsNone(parse_sl_update("BUY GOLD SL 4090 TP1 4120 move SL to 4105"))
        self.assertIsNone(parse_sl_update("TP1 4120 move SL to 4105"))

    def test_unrelated_messages(self):
        self.assertIsNone(parse_sl_update("good morning everyone"))
        self.assertIsNone(parse_sl_update(""))


class SymbolTests(unittest.TestCase):
    def test_normalize_and_canonical(self):
        self.assertEqual(normalize("xau/usd"), "XAUUSD")
        self.assertEqual(canonical_symbol("GOLD"), "XAUUSD")
        self.assertEqual(canonical_symbol("xau"), "XAUUSD")
        self.assertEqual(canonical_symbol("DOW"), "US30")
        self.assertEqual(canonical_symbol("NOPE"), "")

    def test_broker_defaults_from_v1(self):
        self.assertEqual(resolve_broker_symbol("US30"), "US30.a")
        self.assertEqual(resolve_broker_symbol("GER40"), "DE40.cash")
        self.assertEqual(resolve_broker_symbol("XAUUSD"), "XAUUSD")

    def test_alias_resolves_to_canonical_broker_symbol(self):
        """V1 envoyait 'XAU' ou 'DOW' tels quels au broker (config.SYMBOL_MAP ne les connaissait pas)."""
        self.assertEqual(resolve_broker_symbol("XAU"), "XAUUSD")
        self.assertEqual(resolve_broker_symbol("DOW"), "US30.a")
        self.assertEqual(resolve_broker_symbol("SILVER"), "XAGUSD")

    def test_overrides_by_alias_then_canonical(self):
        overrides = {"silver": "XAGUSD.m", "XAUUSD": "GOLD.x"}
        self.assertEqual(resolve_broker_symbol("SILVER", overrides), "XAGUSD.m")
        self.assertEqual(resolve_broker_symbol("GOLD", overrides), "GOLD.x")
        self.assertEqual(resolve_broker_symbol("XAUUSD", overrides), "GOLD.x")
        self.assertEqual(resolve_broker_symbol("BTC", overrides), "BTCUSD")

    def test_unknown_symbol_is_passed_through(self):
        self.assertEqual(resolve_broker_symbol("FOOBAR"), "FOOBAR")


if __name__ == "__main__":
    unittest.main()
