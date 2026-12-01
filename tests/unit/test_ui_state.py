import unittest

from v2.core import events as ev
from v2.ui.state import ALERT_TIMEOUT_S, CASCADE_KEYS, CASCADE_LAYOUT, AlertTracker, CascadeInputs, CascadeModel, LogBuffer


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class AlertTrackerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.alert = AlertTracker(timeout_s=30, clock=self.clock)

    def test_error_events_raise_the_alert(self):
        for event, level in ((ev.WorkerFailed(login=1, account="a", error="x"), "ERROR"),
                             (ev.TradeUpdated(login=1, account="a", message="m", level="ERROR"), "ERROR"),
                             (ev.TradeUpdated(login=1, account="a", message="m", level="CRITICAL"), "CRITICAL"),
                             (ev.EmergencyCompleted(closed=1, cancelled=0, failed=2), "CRITICAL")):
            self.alert.clear()
            self.assertTrue(self.alert.on_event(event), event)
            self.assertEqual((self.alert.active, self.alert.level), (True, level))

    def test_normal_events_do_not_raise_it(self):
        for event in (ev.SignalReceived(signal_id="s"), ev.TradeUpdated(login=1, account="a", message="ok"),
                      ev.EmergencyCompleted(closed=1, cancelled=0, failed=0), ev.MarketUpdated(symbol="X", online=False),
                      ev.RiskRejected(signal_id="s", login=1, account="a", reason="r")):
            self.assertFalse(self.alert.on_event(event), event)
        self.assertFalse(self.alert.active)

    def test_logs_raise_it_only_for_error_levels(self):
        self.assertFalse(self.alert.on_log("WARNING"))
        self.assertTrue(self.alert.on_log("ERROR"))
        self.assertTrue(self.alert.active)

    def test_alert_returns_to_nominal_after_the_timeout(self):
        self.alert.on_log("ERROR")
        self.clock.now += ALERT_TIMEOUT_S - 1
        self.assertTrue(self.alert.active)
        self.clock.now += 2
        self.assertEqual((self.alert.active, self.alert.level), (False, ""))

    def test_a_new_error_extends_the_alert(self):
        self.alert.on_log("ERROR")
        self.clock.now += 25
        self.alert.on_log("ERROR")
        self.clock.now += 25
        self.assertTrue(self.alert.active)

    def test_clear(self):
        self.alert.on_log("CRITICAL")
        self.alert.clear()
        self.assertFalse(self.alert.active)


class LogBufferTests(unittest.TestCase):
    def test_buffer_is_capped_at_2000_lines_keeping_the_newest(self):
        buffer = LogBuffer()
        buffer.extend(("INFO", f"ligne {i}") for i in range(2500))
        self.assertEqual((len(buffer), buffer.max_lines), (2000, 2000))
        self.assertEqual((buffer.lines[0][1], buffer.lines[-1][1]), ("ligne 500", "ligne 2499"))

    def test_add_and_clear(self):
        buffer = LogBuffer(3)
        for i in range(5):
            buffer.add("INFO", str(i))
        self.assertEqual([t for _, t in buffer.lines], ["2", "3", "4"])
        buffer.clear()
        self.assertEqual(len(buffer), 0)


class CascadeModelTests(unittest.TestCase):
    model = CascadeModel(rng=lambda: "1")

    def test_layout_is_a_4_by_3_matrix_with_unique_keys(self):
        self.assertEqual([len(row) for row in CASCADE_LAYOUT], [4, 4, 4])
        self.assertEqual(len(set(CASCADE_KEYS)), 12)

    def test_every_key_gets_a_text(self):
        self.assertEqual(set(self.model.render(CascadeInputs())), set(CASCADE_KEYS))

    def test_live_market_data(self):
        texts = self.model.render(CascadeInputs(price=2345.678, week_high=2400.0, week_low=2200.5, market_online=True,
                                                accounts_active=3, accounts_live=1, tracked_trades=2, risk_mode="ENGAGED",
                                                telegram="LISTENING", cpu=7, mem=42))
        self.assertEqual(texts["price"], "GC=F // 2345.68")
        self.assertEqual((texts["high"], texts["low"]), ("W-HIGH // 2400.00", "W-LOW // 2200.50"))
        self.assertEqual((texts["feed"], texts["accounts"]), ("YAHOO // ONLINE", "MT5 ACCTS // 3 (1 LIVE)"))
        self.assertEqual((texts["trades"], texts["risk"], texts["telegram"]), ("TRACKED // 2", "RISK // ENGAGED", "TELEGRAM // LISTENING"))
        self.assertEqual((texts["cpu"], texts["mem"]), ("CPU // 07%", "MEM // 42%"))

    def test_offline_market_shows_placeholders_never_stale_prices(self):
        texts = self.model.render(CascadeInputs(price=2345.0, week_high=1, week_low=1, market_online=False))
        self.assertEqual((texts["price"], texts["high"], texts["feed"]), ("GC=F // --.--", "W-HIGH // --.--", "YAHOO // OFFLINE"))

    def test_spread_is_never_read_continuously_from_the_broker(self):
        self.assertEqual(self.model.render(CascadeInputs())["spread"], "SPREAD // ON TRADE")

    def test_unknown_system_values_and_telegram_states(self):
        texts = self.model.render(CascadeInputs())
        self.assertEqual((texts["cpu"], texts["mem"], texts["telegram"], texts["accounts"]),
                         ("CPU // --", "MEM // --", "TELEGRAM // IDLE", "MT5 ACCTS // 0"))
        self.assertEqual(self.model.render(CascadeInputs(telegram="STOPPING"))["telegram"], "TELEGRAM // STOPPING")

    def test_flux_is_ten_binary_digits(self):
        flux = CascadeModel().render(CascadeInputs())["flux"]
        self.assertRegex(flux, r"^FLUX // [01]{10}$")


if __name__ == "__main__":
    unittest.main()
