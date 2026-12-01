import logging
import queue
import threading
import unittest

from v2.core import events as ev
from v2.core.events import EventBus


class EventBusTests(unittest.TestCase):
    def test_subscribers_receive_matching_events_only(self):
        bus, got = EventBus(), []
        bus.subscribe(got.append, ev.SignalRejected)
        bus.publish(ev.SignalRejected(signal_id="a", reason="x"))
        bus.publish(ev.SignalDuplicate(signal_id="b"))
        self.assertEqual([type(e) for e in got], [ev.SignalRejected])

    def test_subscribing_without_types_receives_everything(self):
        bus, got = EventBus(), []
        bus.subscribe(got.append)
        bus.publish(ev.SignalDuplicate(signal_id="a"))
        bus.publish(ev.WorkerFailed(login=1, account="x", error="e"))
        self.assertEqual(len(got), 2)

    def test_unsubscribe(self):
        bus, got = EventBus(), []
        unsubscribe = bus.subscribe(got.append)
        bus.publish(ev.SignalDuplicate(signal_id="a"))
        unsubscribe()
        unsubscribe()  # idempotent
        bus.publish(ev.SignalDuplicate(signal_id="b"))
        self.assertEqual(len(got), 1)

    def test_a_failing_subscriber_does_not_break_the_others_or_the_publisher(self):
        bus, got = EventBus(), []

        def boom(event):
            raise RuntimeError("subscriber bug")

        bus.subscribe(boom)
        bus.subscribe(got.append)
        with self.assertLogs("v2.core.events", level=logging.ERROR):
            bus.publish(ev.SignalDuplicate(signal_id="a"))
        self.assertEqual(len(got), 1)

    def test_a_subscriber_can_unsubscribe_while_handling(self):
        bus, got = EventBus(), []
        holder = {}

        def once(event):
            got.append(event)
            holder["off"]()

        holder["off"] = bus.subscribe(once)
        bus.publish(ev.SignalDuplicate(signal_id="a"))
        bus.publish(ev.SignalDuplicate(signal_id="b"))
        self.assertEqual(len(got), 1)

    def test_queue_for_another_thread(self):
        bus = EventBus()
        q, off = bus.queue(ev.TradeClosed)
        bus.publish(ev.TradeClosed(login=1, account="a", ticket_tp1=5))
        bus.publish(ev.SignalDuplicate(signal_id="ignored"))
        self.assertEqual(q.get_nowait().ticket_tp1, 5)
        self.assertTrue(q.empty())
        off()
        bus.publish(ev.TradeClosed(login=1, account="a", ticket_tp1=6))
        self.assertTrue(q.empty())

    def test_full_queue_drops_the_oldest_events(self):
        bus = EventBus()
        q, _ = bus.queue(maxsize=3)
        for i in range(10):
            bus.publish(ev.SignalDuplicate(signal_id=str(i)))
        self.assertEqual([q.get_nowait().signal_id for _ in range(3)], ["7", "8", "9"])
        with self.assertRaises(queue.Empty):
            q.get_nowait()

    def test_concurrent_publishers(self):
        bus, got, lock = EventBus(), [], threading.Lock()

        def handler(event):
            with lock:
                got.append(event)

        bus.subscribe(handler)
        threads = [threading.Thread(target=lambda: [bus.publish(ev.SignalDuplicate(signal_id="x")) for _ in range(100)])
                   for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(got), 800)

    def test_events_are_immutable_and_timestamped(self):
        event = ev.SignalDuplicate(signal_id="a")
        self.assertGreater(event.ts, 0)
        with self.assertRaises(Exception):
            event.signal_id = "b"  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
