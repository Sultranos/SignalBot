import asyncio
import threading
import time
import unittest
from unittest import mock

from v2.config.profiles import AccountValidationError
from v2.config.settings import Settings
from v2.core import events as ev
from v2.core.events import EventBus
from v2.runtime import AsyncRunner, BotRuntime
from v2.storage import SqliteStorage
from v2.tests.fakes import FakeBroker, FakeSession, make_account, make_trade

TELEGRAM_ENV = {"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "h", "TELEGRAM_CHANNEL_ID": "-100"}


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class AsyncRunnerTests(unittest.TestCase):
    def test_runs_a_coroutine_in_its_own_thread_and_stops_without_blocking(self):
        started = threading.Event()

        async def work(stop: asyncio.Event):
            started.set()
            await stop.wait()

        runner = AsyncRunner("t", work)
        self.addCleanup(runner.join, 5)
        self.assertFalse(runner.running)
        runner.start()
        self.assertTrue(started.wait(5))
        self.assertTrue(runner.running)
        begin = time.monotonic()
        runner.stop()
        self.assertLess(time.monotonic() - begin, 0.5)
        self.assertTrue(wait_for(lambda: not runner.running))
        self.assertFalse(runner.stopping)

    def test_starting_twice_runs_a_single_coroutine(self):
        calls = []

        async def work(stop: asyncio.Event):
            calls.append(1)
            await stop.wait()

        runner = AsyncRunner("t", work)
        runner.start()
        runner.start()
        self.assertTrue(wait_for(lambda: calls))
        runner.stop()
        runner.join(5)
        self.assertEqual(calls, [1])

    def test_can_be_restarted_after_a_stop(self):
        calls = []

        async def work(stop: asyncio.Event):
            calls.append(1)
            await stop.wait()

        runner = AsyncRunner("t", work)
        for expected in (1, 2):
            runner.start()
            self.assertTrue(wait_for(lambda: len(calls) == expected))
            runner.stop()
            runner.join(5)
            self.assertFalse(runner.running)

    def test_an_exception_is_reported_and_the_runner_ends(self):
        errors = []

        async def work(stop: asyncio.Event):
            raise ValueError("boom")

        runner = AsyncRunner("t", work, errors.append)
        with self.assertLogs("v2.runtime", level="ERROR"):
            runner.start()
            runner.join(5)
        self.assertEqual([str(e) for e in errors], ["boom"])
        self.assertFalse(runner.running)

    def test_stop_on_a_runner_that_never_started_is_harmless(self):
        runner = AsyncRunner("t", lambda stop: asyncio.sleep(0))
        runner.stop()
        runner.join(1)


class FakeSource:
    instances: list["FakeSource"] = []

    def __init__(self, settings, engine, accounts, bus, **kwargs):
        self.settings, self.engine, self.accounts, self.kwargs = settings, engine, accounts, kwargs
        self.running = threading.Event()
        FakeSource.instances.append(self)

    async def run(self, stop: asyncio.Event):
        self.running.set()
        await stop.wait()


class FakeFeed:
    instances: list["FakeFeed"] = []

    def __init__(self, bus):
        self.started = threading.Event()
        FakeFeed.instances.append(self)

    async def run(self, stop: asyncio.Event):
        self.started.set()
        await stop.wait()


class RuntimeTestCase(unittest.TestCase):
    def build(self, accounts=(), env=TELEGRAM_ENV, sessions=None):
        FakeSource.instances, FakeFeed.instances = [], []
        self.settings = Settings.load(env=env)
        self.storage = SqliteStorage()
        self.addCleanup(self.storage.close)
        for account in accounts:
            self.storage.accounts.upsert(account)
        self.broker = FakeBroker(sessions if sessions is not None else [FakeSession(a) for a in accounts])
        self.bus = EventBus()
        self.events, _ = self.bus.queue()
        self.runtime = BotRuntime(self.settings, self.storage, self.bus, self.broker,
                                  source_factory=FakeSource, feed_factory=FakeFeed)
        self.addCleanup(self.runtime.shutdown)
        patcher = mock.patch.multiple("v2.runtime", TRACK_ACTIVE_S=0.02, TRACK_IDLE_S=0.02)
        patcher.start()
        self.addCleanup(patcher.stop)
        return self.runtime

    def errors(self):
        out = []
        while not self.events.empty():
            event = self.events.get_nowait()
            if isinstance(event, ev.TradeUpdated) and event.level == "ERROR":
                out.append(event.message)
        return out


class ListeningTests(RuntimeTestCase):
    def test_start_listens_to_telegram_and_stop_pauses_it(self):
        runtime = self.build([make_account(1, live=False)])
        runtime.start()
        self.assertTrue(wait_for(lambda: FakeSource.instances and FakeSource.instances[0].running.is_set()))
        self.assertTrue(runtime.listening)
        runtime.stop()
        self.assertTrue(wait_for(lambda: not runtime.listening))

    def test_missing_telegram_settings_are_reported_and_nothing_starts(self):
        runtime = self.build(env={})
        with self.assertLogs("v2.runtime", level="ERROR"):
            runtime.start()
        self.assertFalse(runtime.listening)
        self.assertEqual(FakeSource.instances, [])
        errors = self.errors()
        self.assertEqual(len(errors), 1)
        self.assertIn("TELEGRAM_API_ID", errors[0])
        self.assertFalse(runtime._background.running)  # rien ne démarre sans réglages valides

    def test_the_source_receives_the_engine_and_a_fresh_account_list_each_time(self):
        runtime = self.build([make_account(1, live=False), make_account(2, live=False, enabled=False)])
        runtime.start()
        self.assertTrue(wait_for(lambda: FakeSource.instances))
        source = FakeSource.instances[0]
        self.assertIs(source.engine, runtime.engine)
        self.assertEqual([a.login for a in source.accounts()], [1])  # seuls les comptes actifs reçoivent un signal
        self.storage.accounts.set_enabled(2, True)
        self.assertEqual({a.login for a in source.accounts()}, {1, 2})

    def test_the_telegram_session_is_the_v2_one(self):
        runtime = self.build([make_account(1, live=False)])
        runtime.start()
        self.assertTrue(wait_for(lambda: FakeSource.instances))
        self.assertEqual(FakeSource.instances[0].kwargs["session_path"].name, "telegram_v2")

    def test_isolated_terminals_are_prepared_before_the_first_signal(self):
        runtime = self.build([make_account(1, live=False)])
        prepared = []
        self.broker.prepare = prepared.append
        runtime.start()
        self.assertTrue(wait_for(lambda: FakeSource.instances and FakeSource.instances[0].running.is_set()))
        self.assertEqual([[a.login for a in batch] for batch in prepared], [[1]])


class AccountValidationTests(RuntimeTestCase):
    def test_invalid_accounts_block_every_trade_and_are_reported_once(self):
        runtime = self.build([make_account(1, live=False)])
        with mock.patch.object(self.storage.accounts, "load_active", side_effect=AccountValidationError(["serveur invalide"])):
            with self.assertLogs("v2.runtime", level="ERROR"):
                self.assertEqual(runtime.accounts(), [])
            self.assertEqual(runtime.accounts(), [])
        errors = self.errors()
        self.assertEqual(len(errors), 1)
        self.assertIn("serveur invalide", errors[0])
        self.assertEqual([a.login for a in runtime.accounts()], [1])  # corrigé : le blocage disparaît

    def test_the_same_error_is_reported_again_after_recovery(self):
        runtime = self.build([make_account(1, live=False)])
        failing = mock.patch.object(self.storage.accounts, "load_active", side_effect=AccountValidationError(["x"]))
        with failing, self.assertLogs("v2.runtime", level="ERROR"):
            runtime.accounts()
        runtime.accounts()
        with failing, self.assertLogs("v2.runtime", level="ERROR"):
            runtime.accounts()
        self.assertEqual(len(self.errors()), 2)


class BackgroundTests(RuntimeTestCase):
    def test_the_market_feed_runs_without_telegram_and_without_touching_the_broker(self):
        runtime = self.build([make_account(1, live=False)])
        runtime.start_background()
        self.assertTrue(wait_for(lambda: FakeFeed.instances and FakeFeed.instances[0].started.is_set()))
        time.sleep(0.15)  # plusieurs cycles de suivi sans trade
        self.assertEqual(self.broker.run_calls, 0)  # silence total de MT5 au repos
        self.assertTrue(all(not held for held in self.broker.holds))  # aucune session retenue sans trade

    def test_an_open_trade_is_tracked_even_while_telegram_is_paused(self):
        account = make_account(1, live=False)
        session = FakeSession(account)
        session.positions.update({1, 2})
        runtime = self.build([account], sessions=[session])
        self.storage.trades.add(make_trade(account_login=1))
        runtime.start()
        self.assertTrue(wait_for(lambda: FakeSource.instances))
        runtime.stop()  # PAUSE
        self.assertTrue(wait_for(lambda: not runtime.listening))
        calls = self.broker.run_calls
        self.assertTrue(wait_for(lambda: self.broker.run_calls >= calls + 3), "le suivi doit continuer en pause")
        self.assertEqual(len(self.storage.trades.list_open()), 1)

    def test_a_disabled_account_with_an_open_trade_is_still_tracked(self):
        account = make_account(1, live=False, enabled=False)
        session = FakeSession(account)
        session.positions.update({1, 2})
        runtime = self.build([account], sessions=[session])
        self.storage.trades.add(make_trade(account_login=1))
        runtime.start_background()
        self.assertTrue(wait_for(lambda: self.broker.run_calls >= 2))

    def test_a_tracking_error_never_kills_the_loop(self):
        runtime = self.build([make_account(1, live=False)])
        calls = []

        def flaky(accounts):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return 0

        runtime.engine.track_once = flaky
        self.storage.trades.add(make_trade(account_login=1))
        with self.assertLogs("v2.runtime", level="ERROR"):
            runtime.start_background()
            self.assertTrue(wait_for(lambda: len(calls) >= 3))


class EmergencyTests(RuntimeTestCase):
    def test_close_all_covers_every_account_with_credentials_even_disabled_ones(self):
        accounts = [make_account(1, live=True), make_account(2, live=False, enabled=False)]
        sessions = [FakeSession(a) for a in accounts]
        sessions[0].positions.add(11)
        sessions[1].positions.add(21)
        runtime = self.build(accounts, sessions=sessions)
        outcome = runtime.close_all_positions()
        self.assertEqual(self.broker.priorities, [True])
        self.assertIsNotNone(outcome)
        self.assertEqual(sorted(self.broker.sessions), [1, 2])


class ShutdownTests(RuntimeTestCase):
    def test_shutdown_stops_both_tasks_and_releases_the_broker(self):
        runtime = self.build([make_account(1, live=False)])
        runtime.start()
        self.assertTrue(wait_for(lambda: FakeSource.instances and FakeSource.instances[0].running.is_set()))
        self.assertTrue(wait_for(lambda: runtime._background.running))
        runtime.shutdown()
        self.assertFalse(runtime._listen.running)
        self.assertFalse(runtime._background.running)
        self.assertTrue(self.broker.shut_down)

    def test_apply_settings_updates_the_engine_parameters(self):
        runtime = self.build([make_account(1, live=False)])
        fresh = Settings.load(env={**TELEGRAM_ENV, "RISK_MODE": "FIXED_PER_TRADE", "FIXED_TRADE_RISK_PCT": "0.02"})
        runtime.apply_settings(fresh)
        self.assertEqual(runtime.engine._params.risk_mode.name, "ENGAGED")
        self.assertEqual(runtime.engine._params.fixed_trade_risk_pct, 2.0)


if __name__ == "__main__":
    unittest.main()
