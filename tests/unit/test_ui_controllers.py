import logging
import queue
import threading
import time
import unittest

from v2.core import events as ev
from v2.core.events import EventBus
from v2.ui.controllers import AppController, PromptBroker, QueueLogHandler, UiEventPump


class FakeRuntime:
    def __init__(self):
        self.listening = False
        self.stopping = False
        self.calls: list[str] = []
        self.emergency_gate: threading.Event | None = None
        self.emergency_error: Exception | None = None
        self.test_gate: threading.Event | None = None
        self.test_error: Exception | None = None

    def start(self):
        self.calls.append("start")
        self.listening = True

    def stop(self):
        self.calls.append("stop")
        self.listening = False

    def close_all_positions(self):
        self.calls.append("close_all")
        if self.emergency_gate:
            self.emergency_gate.wait(5)
        if self.emergency_error:
            raise self.emergency_error
        return "outcome"

    def warm_up_terminal(self, login):
        self.calls.append(f"test:{login}")
        if self.test_gate:
            self.test_gate.wait(5)
        if self.test_error:
            raise self.test_error

    def apply_settings(self, settings):
        self.calls.append("apply")

    def shutdown(self):
        self.calls.append("shutdown")


class UiEventPumpTests(unittest.TestCase):
    def test_events_are_dispatched_in_the_draining_thread_only(self):
        bus, threads = EventBus(), []
        pump = UiEventPump(bus)
        pump.on(ev.SignalReceived, lambda e: threads.append(threading.current_thread().name))
        publisher = threading.Thread(target=lambda: bus.publish(ev.SignalReceived(signal_id="s")), name="engine-thread")
        publisher.start()
        publisher.join()
        self.assertEqual(threads, [])  # rien n'est exécuté dans le thread émetteur
        self.assertEqual(pump.drain(), 1)
        self.assertEqual(threads, [threading.current_thread().name])

    def test_handlers_receive_only_their_event_types(self):
        bus, got = EventBus(), []
        pump = UiEventPump(bus)
        pump.on(ev.TradeClosed, lambda e: got.append(("closed", e.ticket_tp1)))
        pump.on(ev.Event, lambda e: got.append(("any", type(e).__name__)))
        bus.publish(ev.SignalDuplicate(signal_id="a"))
        bus.publish(ev.TradeClosed(login=1, account="a", ticket_tp1=9))
        pump.drain()
        self.assertEqual(got, [("any", "SignalDuplicate"), ("closed", 9), ("any", "TradeClosed")])

    def test_drain_is_bounded_to_keep_the_ui_fluid(self):
        bus = EventBus()
        pump = UiEventPump(bus)
        for i in range(50):
            bus.publish(ev.SignalDuplicate(signal_id=str(i)))
        self.assertEqual(pump.drain(limit=20), 20)
        self.assertEqual(pump.drain(limit=20), 20)
        self.assertEqual(pump.drain(limit=20), 10)
        self.assertEqual(pump.drain(), 0)

    def test_a_failing_handler_does_not_block_the_others(self):
        bus, got = EventBus(), []
        pump = UiEventPump(bus)
        pump.on(ev.SignalDuplicate, lambda e: 1 / 0)
        pump.on(ev.SignalDuplicate, lambda e: got.append(e.signal_id))
        bus.publish(ev.SignalDuplicate(signal_id="x"))
        with self.assertLogs("v2.ui.controllers", level=logging.ERROR):
            pump.drain()
        self.assertEqual(got, ["x"])

    def test_close_unsubscribes(self):
        bus = EventBus()
        pump = UiEventPump(bus)
        pump.close()
        bus.publish(ev.SignalDuplicate(signal_id="x"))
        self.assertEqual(pump.drain(), 0)

    def test_queue_overflow_drops_the_oldest_events(self):
        bus = EventBus()
        pump = UiEventPump(bus, maxsize=5)
        for i in range(20):
            bus.publish(ev.SignalDuplicate(signal_id=str(i)))
        seen = []
        pump.on(ev.SignalDuplicate, lambda e: seen.append(e.signal_id))
        pump.drain()
        self.assertEqual(seen, ["15", "16", "17", "18", "19"])


class QueueLogHandlerTests(unittest.TestCase):
    def test_records_are_queued_with_level_and_formatted_text(self):
        sink = queue.Queue()
        handler = QueueLogHandler(sink)
        logger = logging.getLogger("v2.test.queue_handler")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        logger.error("boom %s", 42)
        level, text = sink.get_nowait()
        self.assertEqual(level, "ERROR")
        self.assertIn("[ERROR] v2.test.queue_handler: boom 42", text)

    def test_a_full_queue_never_raises_into_the_bot(self):
        sink = queue.Queue(maxsize=1)
        handler = QueueLogHandler(sink)
        record = logging.LogRecord("x", logging.INFO, "f", 1, "m", None, None)
        handler.emit(record)
        handler.emit(record)  # file pleine : ligne perdue, pas d'exception
        self.assertEqual(sink.qsize(), 1)


class PromptBrokerTests(unittest.TestCase):
    def serve(self, broker, answer, shown=None):
        """Simule le thread Tk : traite les demandes jusqu'à la première."""
        def loop():
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                done = []
                broker.poll(lambda req: (shown.append(req) if shown is not None else None, req.respond(answer), done.append(1)))
                if done:
                    return
                time.sleep(0.01)

        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        return thread

    def test_ask_blocks_the_caller_until_the_ui_answers(self):
        broker, shown = PromptBroker(timeout_s=5), []
        broker.attach()
        self.serve(broker, " 12345 ", shown)
        self.assertEqual(broker.ask("Code Telegram", "Code ?"), "12345")
        self.assertEqual((shown[0].kind, shown[0].title, shown[0].secret), ("ask", "Code Telegram", False))

    def test_secret_flag_is_forwarded(self):
        broker, shown = PromptBroker(timeout_s=5), []
        broker.attach()
        self.serve(broker, "pw", shown)
        broker.ask("2FA", "mot de passe", secret=True)
        self.assertTrue(shown[0].secret)

    def test_confirmation_returns_true_only_on_an_explicit_yes(self):
        for answer, expected in ((True, True), (False, False), (None, False)):
            broker = PromptBroker(timeout_s=5)
            broker.attach()
            self.serve(broker, answer)
            self.assertIs(broker.confirm("Signal", "Exécuter ?"), expected)

    def test_cancelled_input_raises_for_telethon_callbacks(self):
        broker = PromptBroker(timeout_s=5)
        broker.attach()
        self.serve(broker, None)
        with self.assertRaises(RuntimeError):
            broker.require("Code Telegram", "Code ?")

    def test_no_interface_means_no_blocking_and_no_implicit_consent(self):
        broker = PromptBroker(timeout_s=0.2)
        started = time.monotonic()
        self.assertIsNone(broker.ask("t", "p"))
        self.assertFalse(broker.confirm("t", "p"))
        self.assertLess(time.monotonic() - started, 0.15)

    def test_timeout_without_answer(self):
        broker = PromptBroker(timeout_s=0.1)
        broker.attach()
        self.assertIsNone(broker.ask("t", "p"))
        self.assertFalse(broker.confirm("t", "p"))

    def test_detach_stops_new_requests(self):
        broker = PromptBroker(timeout_s=0.1)
        broker.attach()
        broker.detach()
        started = time.monotonic()
        self.assertIsNone(broker.ask("t", "p"))
        self.assertLess(time.monotonic() - started, 0.09)

    def test_a_dialog_error_answers_none_instead_of_hanging_the_bot(self):
        broker = PromptBroker(timeout_s=5)
        broker.attach()
        results = []
        thread = threading.Thread(target=lambda: results.append(broker.ask("t", "p")))
        thread.start()
        with self.assertLogs("v2.ui.controllers", level=logging.ERROR):
            deadline = time.monotonic() + 5
            while thread.is_alive() and time.monotonic() < deadline:
                broker.poll(lambda req: 1 / 0)
                time.sleep(0.01)
        thread.join(2)
        self.assertEqual(results, [None])

    def test_late_double_answers_are_ignored(self):
        broker = PromptBroker(timeout_s=5)
        broker.attach()
        self.serve(broker, "ok")
        self.assertEqual(broker.ask("t", "p"), "ok")


class AppControllerTests(unittest.TestCase):
    def setUp(self):
        self.runtime, self.bus = FakeRuntime(), EventBus()
        self.events, _ = self.bus.queue()
        self.controller = AppController(self.runtime, self.bus)

    def wait_idle(self):
        deadline = time.monotonic() + 5
        while self.controller.emergency_busy and time.monotonic() < deadline:
            time.sleep(0.01)

    def test_toggle_starts_then_pauses(self):
        self.assertEqual(self.controller.state, "paused")
        self.assertEqual(self.controller.toggle(), "start")
        self.assertEqual(self.controller.state, "listening")
        self.assertEqual(self.controller.toggle(), "stop")
        self.assertEqual(self.runtime.calls, ["start", "stop"])

    def test_toggle_is_ignored_while_stopping(self):
        self.runtime.listening, self.runtime.stopping = True, True
        self.assertEqual(self.controller.state, "stopping")
        self.assertEqual(self.controller.toggle(), "ignored")
        self.assertEqual(self.runtime.calls, [])

    def test_emergency_runs_in_a_separate_thread_and_never_blocks_the_caller(self):
        self.runtime.emergency_gate = gate = threading.Event()
        started = time.monotonic()
        self.assertTrue(self.controller.emergency())
        self.assertLess(time.monotonic() - started, 0.5)  # rendu immédiatement, même si la fermeture dure
        self.assertTrue(self.controller.emergency_busy)
        gate.set()
        self.wait_idle()
        self.assertFalse(self.controller.emergency_busy)
        self.assertEqual(self.runtime.calls, ["close_all"])

    def test_a_second_emergency_while_one_runs_is_refused(self):
        self.runtime.emergency_gate = gate = threading.Event()
        self.assertTrue(self.controller.emergency())
        self.assertFalse(self.controller.emergency())
        gate.set()
        self.wait_idle()
        self.assertTrue(self.controller.emergency())
        self.wait_idle()
        self.assertEqual(self.runtime.calls.count("close_all"), 2)

    def test_emergency_failure_is_published_as_a_critical_event_and_releases_the_lock(self):
        self.runtime.emergency_error = RuntimeError("broker down")
        with self.assertLogs("v2.ui.controllers", level=logging.ERROR):
            self.controller.emergency()
            self.wait_idle()
        published = []
        while not self.events.empty():
            published.append(self.events.get_nowait())
        self.assertTrue(any(isinstance(e, ev.TradeUpdated) and e.level == "CRITICAL" and "broker down" in e.message for e in published))
        self.assertTrue(any(isinstance(e, ev.EmergencyCompleted) and e.failed == 1 for e in published))
        self.runtime.emergency_error = None
        self.assertTrue(self.controller.emergency())
        self.wait_idle()


if __name__ == "__main__":
    unittest.main()
