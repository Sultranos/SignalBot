"""Réglages appliqués à chaud par le runtime : filtres Telegram, magic number et terminal MT5."""
import dataclasses
import unittest

from v2.config.settings import SignalFilters, Settings
from v2.tests.fakes import make_account
from v2.tests.unit.test_runtime import FakeSource, RuntimeTestCase, TELEGRAM_ENV, wait_for


class RuntimeSettingsTests(RuntimeTestCase):
    def test_the_source_reads_the_filters_of_the_current_settings(self):
        runtime = self.build([make_account(1, live=False)])
        runtime.start()
        self.assertTrue(wait_for(lambda: FakeSource.instances))
        filters = FakeSource.instances[0].kwargs["filters"]
        self.assertEqual(filters(), SignalFilters())
        runtime.apply_settings(Settings.load(env={**TELEGRAM_ENV, "MAX_SIGNAL_AGE_SEC": "600", "IGNORED_KEYWORDS": "PROMO"}))
        self.assertEqual(filters(), SignalFilters((), ("PROMO",), 600))  # même objet fonction : relu à chaud

    def test_accounts_on_the_default_magic_follow_the_configured_one(self):
        custom = dataclasses.replace(make_account(2, live=False), magic_number=777)
        runtime = self.build([make_account(1, live=False), custom])
        self.assertEqual({a.login: a.magic_number for a in runtime.accounts()}, {1: 123456, 2: 777})
        runtime.apply_settings(Settings.load(env={**TELEGRAM_ENV, "MT5_MAGIC_NUMBER": "202600"}))
        self.assertEqual({a.login: a.magic_number for a in runtime.accounts()}, {1: 202600, 2: 777})
        self.assertEqual({a.login: a.magic_number for a in runtime._all_accounts()}, {1: 202600, 2: 777})
        self.assertEqual(self.storage.accounts.get(1).magic_number, 123456)  # la base n'est jamais réécrite

    def test_trading_parameters_and_terminal_path_are_pushed_to_the_engine_and_broker(self):
        runtime = self.build([make_account(1, live=False)])
        paths = []
        self.broker.set_base_terminal = paths.append
        runtime.apply_settings(Settings.load(env={**TELEGRAM_ENV, "BE_OFFSET_PIPS": "3", "MT5_DEFAULT_PATH": "D:\\MT5\\terminal64.exe"}))
        self.assertEqual(runtime.engine._params.be_offset_pips, 3.0)
        self.assertEqual(paths, ["D:\\MT5\\terminal64.exe"])


if __name__ == "__main__":
    unittest.main()
