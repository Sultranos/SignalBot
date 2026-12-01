import asyncio
import dataclasses
import logging
import threading
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from v2.config.settings import TelegramSettings
from v2.core import events as ev
from v2.core.engine import Engine
from v2.core.events import EventBus
from v2.core.models import TradingParams
from v2.signals.telegram_source import TelegramSource, TelegramSourceError
from v2.storage import SqliteStorage
from v2.tests.fakes import FakeBroker, FakeSession, make_account

SETTINGS = TelegramSettings(api_id=1, api_hash="h", phone="+33600000000", channel=-1001)
GOOD = "BUY GOLD @ 2000 SL 1990 TP1 2010 TP2 2020"


def message(msg_id=1, text=GOOD, *, fwd=None, reply=False, date=None):
    return SimpleNamespace(id=msg_id, raw_text=text, fwd_from=fwd, is_reply=reply, date=date)


class RecordingEngine:
    def __init__(self):
        self.signals, self.updates = [], []
        self.active = 0
        self.max_active = 0
        self.fail = False
        self.lock = threading.Lock()

    def _work(self):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        threading.Event().wait(0.05)
        with self.lock:
            self.active -= 1
        if self.fail:
            raise RuntimeError("engine bug")

    def handle_signal(self, signal, accounts, raw_text=""):
        self._work()
        self.signals.append((signal, list(accounts), raw_text))
        return True

    def handle_sl_update(self, update, accounts):
        self._work()
        self.updates.append((update, list(accounts)))
        return True


class FakeClient:
    instances: list["FakeClient"] = []

    def __init__(self, session, api_id, api_hash):
        self.session, self.api_id, self.api_hash = session, api_id, api_hash
        self.start_kwargs = None
        self.handlers = []
        self.dialogs = 0
        self.disconnect_calls = 0
        self.start_error: Exception | None = None
        self._disconnected: asyncio.Future | None = None
        FakeClient.instances.append(self)

    async def start(self, **kwargs):
        if self.start_error:
            raise self.start_error
        self.start_kwargs = kwargs

    async def get_dialogs(self):
        self.dialogs += 1

    def add_event_handler(self, callback, event):
        self.handlers.append((callback, event))

    @property
    def disconnected(self):
        if self._disconnected is None:
            self._disconnected = asyncio.get_running_loop().create_future()
        return self._disconnected

    async def disconnect(self):
        self.disconnect_calls += 1


class MessageHandlingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = RecordingEngine()
        self.bus = EventBus()
        self.events, _ = self.bus.queue()
        self.accounts = [make_account(1)]
        self.now = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)
        self.source = TelegramSource(SETTINGS, self.engine, lambda: self.accounts, self.bus, session_path="s",
                                     clock=lambda: self.now.timestamp(), max_message_age_s=120)

    def emitted(self):
        out = []
        while not self.events.empty():
            out.append(self.events.get_nowait())
        return out

    async def test_valid_signal_reaches_the_engine_with_a_stable_id(self):
        await self.source.handle_message(message(42))
        signal, accounts, raw = self.engine.signals[0]
        self.assertEqual((signal.signal_id, signal.source, signal.message_id, signal.symbol), ("telegram:-1001:42", "telegram", 42, "XAUUSD"))
        self.assertEqual((accounts, raw), (self.accounts, GOOD))

    async def test_forwarded_replies_and_short_messages_are_ignored(self):
        await self.source.handle_message(message(1, fwd=object()))
        await self.source.handle_message(message(2, reply=True))
        await self.source.handle_message(message(3, "hi"))
        await self.source.handle_message(message(4, ""))
        self.assertEqual((self.engine.signals, self.engine.updates), ([], []))

    async def test_invalid_signal_is_rejected_with_a_reason_and_never_executed(self):
        await self.source.handle_message(message(5, "BUY GOLD @ 2000 TP1 2010 no stop here"))
        self.assertEqual(self.engine.signals, [])
        rejected = [e for e in self.emitted() if isinstance(e, ev.SignalRejected)]
        self.assertEqual([(e.signal_id, "Stop Loss" in e.reason) for e in rejected], [("telegram:-1001:5", True)])

    async def test_sl_update_goes_to_the_engine_even_as_a_short_reply(self):
        await self.source.handle_message(message(6, "move SL to 2005", reply=True))
        update, accounts = self.engine.updates[0]
        self.assertEqual((update.new_sl, accounts), (2005.0, self.accounts))
        self.assertEqual(self.engine.signals, [])

    async def test_stale_messages_are_ignored_after_a_reconnection_catch_up(self):
        old = self.now - timedelta(minutes=10)
        fresh = self.now - timedelta(seconds=30)
        await self.source.handle_message(message(7, date=old))
        await self.source.handle_message(message(8, date=old, text="move SL to 2005"))
        await self.source.handle_message(message(9, date=fresh))
        self.assertEqual([s.message_id for s, _, _ in self.engine.signals], [9])
        self.assertEqual(self.engine.updates, [])
        self.assertEqual(len([e for e in self.emitted() if isinstance(e, ev.SignalRejected)]), 2)

    async def test_message_without_a_date_is_processed(self):
        await self.source.handle_message(message(10, date=None))
        self.assertEqual(len(self.engine.signals), 1)

    async def test_engine_errors_never_break_the_reception(self):
        self.engine.fail = True
        with self.assertLogs("v2.signals.telegram_source", level=logging.ERROR):
            await self.source.handle_message(message(11))
        self.engine.fail = False
        await self.source.handle_message(message(12))
        self.assertEqual([s.message_id for s, _, _ in self.engine.signals], [12])  # le 1er a échoué, le 2e passe

    async def test_signals_are_processed_one_at_a_time(self):
        await asyncio.gather(*(self.source.handle_message(message(i, f"{GOOD} #{i}")) for i in range(20, 26)))
        self.assertEqual((len(self.engine.signals), self.engine.max_active), (6, 1))

    async def test_text_argument_overrides_the_message_text(self):
        await self.source.handle_message(message(13, text=""), GOOD)
        self.assertEqual(len(self.engine.signals), 1)


class DeduplicationEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_same_telegram_message_is_executed_only_once_even_after_a_restart(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v2.db"
            account = make_account(1)
            session = FakeSession(account)
            broker = FakeBroker([session])
            for _ in range(2):  # le 2e tour simule un redémarrage de l'application (nouvelle base ouverte)
                storage = SqliteStorage(path)
                engine = Engine(broker, storage, EventBus(), TradingParams(sniper_wait_s=0.0))
                source = TelegramSource(SETTINGS, engine, lambda: [account], EventBus(), session_path="s")
                await source.handle_message(message(77))
                await source.handle_message(message(77))  # redélivré par Telegram
                storage.close()
            self.assertEqual(len(session.sent), 2)  # TP1 + TP2 une seule fois
            self.assertEqual(broker.run_calls, 1)


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeClient.instances = []
        self.engine = RecordingEngine()

    def source(self, settings=SETTINGS, **kw):
        kw.setdefault("reconnect_initial_s", 0.01)
        kw.setdefault("reconnect_max_s", 0.05)
        return TelegramSource(settings, self.engine, lambda: [], EventBus(), session_path="sess",
                              client_factory=FakeClient, new_message_event=lambda **k: ("NewMessage", k),
                              code_callback=lambda: "123", password_callback=lambda: "pw", **kw)

    async def wait_for(self, predicate, timeout=3.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return False

    async def test_startup_registers_the_channel_handler_and_stops_cleanly(self):
        stop = asyncio.Event()
        task = asyncio.create_task(self.source().run(stop))
        self.assertTrue(await self.wait_for(lambda: FakeClient.instances and FakeClient.instances[0].handlers))
        client = FakeClient.instances[0]
        self.assertEqual((client.session, client.api_id, client.api_hash), ("sess", 1, "h"))
        self.assertEqual((client.start_kwargs["phone"], client.start_kwargs["code_callback"](), client.start_kwargs["password"]()),
                         ("+33600000000", "123", "pw"))
        self.assertEqual(client.dialogs, 1)
        self.assertEqual(client.handlers[0][1], ("NewMessage", {"chats": -1001, "incoming": True}))
        stop.set()
        await asyncio.wait_for(task, 3)
        self.assertEqual(client.disconnect_calls, 1)

    async def test_stop_before_start_returns_immediately(self):
        stop = asyncio.Event()
        stop.set()
        await asyncio.wait_for(self.source().run(stop), 1)
        self.assertEqual(FakeClient.instances, [])

    async def test_a_dropped_connection_triggers_a_reconnection_with_a_new_client(self):
        stop = asyncio.Event()
        task = asyncio.create_task(self.source().run(stop))
        self.assertTrue(await self.wait_for(lambda: FakeClient.instances and FakeClient.instances[0].handlers))
        FakeClient.instances[0].disconnected.set_result(None)  # Telegram coupe la connexion
        self.assertTrue(await self.wait_for(lambda: len(FakeClient.instances) == 2 and FakeClient.instances[1].handlers))
        self.assertEqual(FakeClient.instances[0].disconnect_calls, 1)
        stop.set()
        await asyncio.wait_for(task, 3)

    async def test_startup_failures_are_retried_with_a_growing_delay(self):
        original = FakeClient.start
        attempts = []

        async def flaky(client, **kwargs):
            attempts.append(asyncio.get_running_loop().time())
            if len(attempts) < 3:
                raise ConnectionError("network down")
            return await original(client, **kwargs)

        FakeClient.start = flaky  # type: ignore[assignment]
        self.addCleanup(setattr, FakeClient, "start", original)
        stop = asyncio.Event()
        with self.assertLogs("v2.signals.telegram_source", level=logging.ERROR):
            # délais 0,1 s puis 0,2 s : bien au-dessus de la résolution du minuteur Windows (~15 ms)
            task = asyncio.create_task(self.source(reconnect_initial_s=0.1, reconnect_max_s=0.5).run(stop))
            self.assertTrue(await self.wait_for(lambda: len(attempts) >= 3 and FakeClient.instances[-1].handlers))
        stop.set()
        await asyncio.wait_for(task, 3)
        self.assertEqual(len(attempts), 3)
        self.assertGreater(attempts[2] - attempts[1], attempts[1] - attempts[0] + 0.04)  # attente croissante

    async def test_stop_interrupts_the_backoff_wait(self):
        original = FakeClient.start

        async def always_down(client, **kwargs):
            raise ConnectionError("down")

        FakeClient.start = always_down  # type: ignore[assignment]
        self.addCleanup(setattr, FakeClient, "start", original)
        stop = asyncio.Event()
        with self.assertLogs("v2.signals.telegram_source", level=logging.ERROR):
            task = asyncio.create_task(self.source(reconnect_initial_s=30, reconnect_max_s=60).run(stop))
            await self.wait_for(lambda: FakeClient.instances)
            await asyncio.sleep(0.05)
            stop.set()
            await asyncio.wait_for(task, 1)  # ne reste pas bloqué 30 s dans l'attente

    async def test_unrecoverable_errors_stop_instead_of_looping(self):
        class ApiIdInvalidError(Exception):
            pass

        original = FakeClient.start

        async def invalid(client, **kwargs):
            raise ApiIdInvalidError("bad api id")

        FakeClient.start = invalid  # type: ignore[assignment]
        self.addCleanup(setattr, FakeClient, "start", original)
        with self.assertRaises(TelegramSourceError):
            await asyncio.wait_for(self.source().run(asyncio.Event()), 2)
        self.assertEqual(len(FakeClient.instances), 1)

    async def test_missing_settings_are_reported(self):
        with self.assertRaises(TelegramSourceError) as ctx:
            await self.source(TelegramSettings()).run(asyncio.Event())
        self.assertIn("TELEGRAM_API_ID", str(ctx.exception))

    async def test_a_message_delivered_through_the_registered_handler_is_processed(self):
        stop = asyncio.Event()
        task = asyncio.create_task(self.source().run(stop))
        self.assertTrue(await self.wait_for(lambda: FakeClient.instances and FakeClient.instances[0].handlers))
        callback = FakeClient.instances[0].handlers[0][0]
        await callback(SimpleNamespace(message=message(99), raw_text=GOOD))
        self.assertEqual([s.message_id for s, _, _ in self.engine.signals], [99])
        stop.set()
        await asyncio.wait_for(task, 3)


if __name__ == "__main__":
    unittest.main()
