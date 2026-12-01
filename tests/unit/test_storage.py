import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from v2.config.profiles import AccountValidationError
from v2.core.models import DeferredFraction, OrderKind, OrderRequest, OrderResult, RiskState, Side
from v2.storage import SqliteStorage
from v2.storage.db import Database
from v2.tests.fakes import make_account, make_trade


def memory_db(case: unittest.TestCase) -> Database:
    db = Database()
    case.addCleanup(db.close)
    return db


def memory_storage(case: unittest.TestCase) -> SqliteStorage:
    storage = SqliteStorage()
    case.addCleanup(storage.close)
    return storage


class DatabaseTests(unittest.TestCase):
    def test_migrations_create_the_schema(self):
        db = memory_db(self)
        self.assertEqual(db.schema_version, 2)
        tables = {r["name"] for r in db.rows("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"accounts", "account_secrets", "signals", "orders", "tracked_trades",
                         "deferred_fractions", "risk_state"} <= tables)

    def test_file_database_uses_wal_and_is_not_remigrated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "v2.db"
            db = Database(path)
            self.assertEqual(db.one("PRAGMA journal_mode")[0], "wal")
            db.execute("INSERT INTO risk_state VALUES (1, '2026-11-16', 100, 0)")
            db.close()
            reopened = Database(path)
            self.assertEqual(reopened.schema_version, 2)
            self.assertEqual(len(reopened.rows("SELECT * FROM risk_state")), 1)
            reopened.close()

    def test_transaction_rolls_back_on_error(self):
        db = memory_db(self)
        with self.assertRaises(RuntimeError):
            with db.transaction():
                db.execute("INSERT INTO risk_state VALUES (1, '2026-11-16', 100, 0)")
                raise RuntimeError("boom")
        self.assertEqual(db.rows("SELECT * FROM risk_state"), [])

    def test_nested_transactions_commit_together_and_roll_back_together(self):
        db = memory_db(self)
        with db.transaction():
            with db.transaction():
                db.execute("INSERT INTO risk_state VALUES (1, '2026-11-16', 100, 0)")
            db.execute("INSERT INTO risk_state VALUES (2, '2026-11-16', 100, 0)")
        self.assertEqual(len(db.rows("SELECT * FROM risk_state")), 2)
        with self.assertRaises(ValueError):
            with db.transaction():
                with db.transaction():
                    db.execute("INSERT INTO risk_state VALUES (3, '2026-11-16', 100, 0)")
                raise ValueError
        self.assertEqual(len(db.rows("SELECT * FROM risk_state")), 2)

    def test_concurrent_writes_from_threads(self):
        db = memory_db(self)
        errors = []

        def worker(offset):
            try:
                for i in range(50):
                    db.execute("INSERT INTO risk_state VALUES (?, '2026-11-16', 1, 0)", (offset * 100 + i,))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((errors, db.one("SELECT COUNT(*) FROM risk_state")[0]), ([], 200))


class SignalLogTests(unittest.TestCase):
    def setUp(self):
        self.storage = memory_storage(self)

    def test_same_message_is_registered_once(self):
        signals = self.storage.signals
        self.assertTrue(signals.register("a", "telegram", 10, "txt", 1.0))
        self.assertFalse(signals.register("b", "telegram", 10, "txt", 2.0))  # même message, autre identifiant
        self.assertFalse(signals.register("a", "telegram", 11, "txt", 3.0))  # même identifiant
        self.assertTrue(signals.register("c", "telegram", 11, "txt", 4.0))
        self.assertTrue(signals.register("d", "other", 10, "txt", 5.0))  # autre source
        self.assertTrue(signals.seen("telegram", 10))
        self.assertFalse(signals.seen("telegram", 99))

    def test_messages_without_id_are_never_deduplicated(self):
        self.assertTrue(self.storage.signals.register("a", "manual", None, "", 1.0))
        self.assertTrue(self.storage.signals.register("b", "manual", None, "", 2.0))

    def test_dedup_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v2.db"
            first = SqliteStorage(path)
            first.signals.register("a", "telegram", 42, "txt", 1.0)
            first.close()
            second = SqliteStorage(path)
            self.assertFalse(second.signals.register("zzz", "telegram", 42, "txt", 9.0))
            second.close()

    def test_status(self):
        self.storage.signals.register("a", "telegram", 1, "", 1.0)
        self.assertEqual(self.storage.signals.status("a"), ("received", ""))
        self.storage.signals.set_status("a", "executed", "2 compte(s)")
        self.assertEqual(self.storage.signals.status("a"), ("executed", "2 compte(s)"))
        self.assertIsNone(self.storage.signals.status("nope"))


class OrderAndRiskTests(unittest.TestCase):
    def test_orders_are_audited(self):
        storage = memory_storage(self)
        request = OrderRequest("XAUUSD", Side.BUY, OrderKind.MARKET, 0.1, 2000.0, 1990.0, 2010.0, 20, 123)
        storage.orders.record("s1", 5, "TP1", request, OrderResult(True, 77, 2000.1, 10009))
        storage.orders.record("s1", 5, "TP2", request, OrderResult(False, retcode=10019, message="No money"))
        rows = storage.orders.for_signal("s1")
        self.assertEqual([(r["label"], r["ok"], r["ticket"], r["retcode"]) for r in rows],
                         [("TP1", 1, 77, 10009), ("TP2", 0, 0, 10019)])
        self.assertEqual((rows[0]["symbol"], rows[0]["side"], rows[0]["fill_price"]), ("XAUUSD", "BUY", 2000.1))

    def test_risk_state_roundtrip_and_update(self):
        risk = memory_storage(self).risk
        self.assertIsNone(risk.get(1))
        risk.save(RiskState(1, "2026-11-16", 10000.0, False))
        risk.save(RiskState(1, "2026-11-16", 10000.0, True))
        self.assertEqual(risk.get(1), RiskState(1, "2026-11-16", 10000.0, True))
        self.assertIsNone(risk.get(2))


class TradeStoreTests(unittest.TestCase):
    def setUp(self):
        self.trades = memory_storage(self).trades

    def test_add_list_roundtrip_with_deferred_fractions(self):
        deferred = (DeferredFraction("TP1-P2", 0.1, 500.0, 2010.0, "TP1"), DeferredFraction("TP2-P3", 0.1, 600.0, 2020.0, "TP2", 1))
        stored = self.trades.add(make_trade(pending_tickets=(9, 10), deferred=deferred))
        self.assertIsNotNone(stored.trade_id)
        loaded = self.trades.list_open()
        self.assertEqual(loaded, [stored])
        self.assertEqual(loaded[0].deferred, deferred)

    def test_save_updates_state_and_replaces_fractions(self):
        stored = self.trades.add(make_trade(deferred=(DeferredFraction("A", 0.1, 5.0, 2010.0),)))
        updated = stored.replace(safe_zone_active=True, peak_price=2008.0, ticket_tp2=99, pending_tickets=(7,),
                                 deferred=(), stop_loss=1995.5)
        self.trades.save(updated)
        self.assertEqual(self.trades.list_open(), [updated])

    def test_closed_trades_leave_the_open_list_but_are_kept(self):
        a, b = self.trades.add(make_trade(ticket_tp1=1)), self.trades.add(make_trade(ticket_tp1=3, account_login=2))
        self.trades.close(a.trade_id, 123.0, "Zone sûre")
        self.assertEqual([t.ticket_tp1 for t in self.trades.list_open()], [3])
        self.assertEqual(self.trades._db.one("SELECT close_reason FROM tracked_trades WHERE id=?", (a.trade_id,))[0], "Zone sûre")

    def test_save_requires_an_identifier(self):
        with self.assertRaises(ValueError):
            self.trades.save(make_trade())

    def test_deleting_a_trade_cascades_to_fractions(self):
        stored = self.trades.add(make_trade(deferred=(DeferredFraction("A", 0.1, 5.0, 2010.0),)))
        self.trades._db.execute("DELETE FROM tracked_trades WHERE id=?", (stored.trade_id,))
        self.assertEqual(self.trades._db.rows("SELECT * FROM deferred_fractions"), [])


class AccountRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.storage = memory_storage(self)
        self.repo = self.storage.accounts

    def test_upsert_and_list_hides_passwords(self):
        self.repo.upsert(make_account(1, live=True, password="s3cret"))
        listed = self.repo.list()
        self.assertEqual((listed[0].login, listed[0].live, listed[0].password), (1, True, ""))
        self.assertEqual(self.repo.get(1, with_secrets=True).password, "s3cret")

    def test_live_flag_is_stored_explicitly(self):
        self.repo.upsert(make_account(1, live=True))
        self.repo.upsert(make_account(2, live=False))
        self.assertEqual([(a.login, a.live, a.badge) for a in self.repo.list()], [(1, True, "[LIVE]"), (2, False, "[DEMO]")])

    def test_invalid_account_is_refused(self):
        with self.assertRaises(AccountValidationError) as ctx:
            self.repo.upsert(make_account(1, live=True, dd=9.0, risk=5.0))
        self.assertEqual(len(ctx.exception.problems), 2)
        self.assertEqual(self.repo.count(), 0)

    def test_new_account_requires_a_password_but_updates_keep_the_old_one(self):
        with self.assertRaises(AccountValidationError):
            self.repo.upsert(make_account(1, password=""))
        self.repo.upsert(make_account(1, password="old"))
        self.repo.upsert(make_account(1, password=""), password=None)  # modification sans nouveau mot de passe
        self.assertEqual(self.repo.get(1, with_secrets=True).password, "old")
        self.repo.upsert(make_account(1), password="new")
        self.assertEqual(self.repo.get(1, with_secrets=True).password, "new")

    def test_order_of_reaction_and_reorder(self):
        for login in (1, 2, 3):
            self.repo.upsert(make_account(login, live=login == 1))
        self.assertEqual([a.login for a in self.repo.list()], [1, 2, 3])
        self.repo.reorder([3])
        self.assertEqual([a.login for a in self.repo.list()], [3, 1, 2])
        self.repo.reorder([2, 3])
        self.assertEqual([a.login for a in self.repo.list()], [2, 3, 1])

    def test_updating_keeps_position(self):
        for login in (1, 2):
            self.repo.upsert(make_account(login))
        self.repo.upsert(make_account(1, name="renamed"))
        self.assertEqual([(a.login, a.name) for a in self.repo.list()], [(1, "renamed"), (2, "acc2")])

    def test_enable_disable_and_delete(self):
        self.repo.upsert(make_account(1))
        self.repo.upsert(make_account(2))
        self.repo.set_enabled(1, False)
        self.assertEqual([a.login for a in self.repo.list(enabled_only=True)], [2])
        self.repo.delete(2)
        self.assertEqual([a.login for a in self.repo.list()], [1])
        self.assertEqual(self.storage.db.rows("SELECT * FROM account_secrets WHERE login=2"), [])

    def test_load_active_returns_secrets_in_order(self):
        self.repo.upsert(make_account(1, password="a"))
        self.repo.upsert(make_account(2, live=False, password="b"))
        self.repo.set_enabled(2, False)
        self.assertEqual([(a.login, a.password) for a in self.repo.load_active()], [(1, "a")])

    def test_load_active_blocks_when_an_enabled_account_became_invalid(self):
        self.repo.upsert(make_account(1))
        self.storage.db.execute("UPDATE accounts SET max_daily_drawdown_pct=9.0 WHERE login=1")  # édition manuelle de la base
        with self.assertRaises(AccountValidationError) as ctx:
            self.repo.load_active()
        self.assertIn("drawdown", str(ctx.exception))

    def test_load_active_ignores_invalid_disabled_accounts(self):
        self.repo.upsert(make_account(1))
        self.storage.db.execute("UPDATE accounts SET max_daily_drawdown_pct=9.0, enabled=0 WHERE login=1")
        self.assertEqual(self.repo.load_active(), [])

    def test_load_active_blocks_on_missing_password(self):
        self.repo.upsert(make_account(1))
        self.storage.db.execute("DELETE FROM account_secrets WHERE login=1")
        with self.assertRaises(AccountValidationError):
            self.repo.load_active()


class LegacyImportTests(unittest.TestCase):
    LEGACY = [
        {"name": "step 1", "login": 111, "password": "pw1", "server": "FTMO-Server3", "path": "",
         "max_daily_drawdown_pct": 9.99, "max_risk_per_trade": 0.04, "magic_number": 123456, "enabled": True},
        {"name": "Demo Beta", "login": 222, "password": "pw2", "server": "MetaQuotes-Demo", "path": "",
         "max_daily_drawdown_pct": 9.99, "max_risk_per_trade": 0.0499, "magic_number": 123456, "enabled": True},
        {"name": "Demo Gamma", "login": 333, "password": "pw3", "server": "MetaQuotes-Demo", "path": "C:/MT5/terminal64.exe",
         "max_risk_per_trade": 0.02, "enabled": False},
    ]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "accounts.json"
        self.path.write_text(json.dumps(self.LEGACY), encoding="utf-8")
        self.repo = memory_storage(self).accounts

    def test_import_keeps_order_infers_live_and_clamps_to_profile_caps(self):
        report = self.repo.import_legacy(self.path)
        accounts = self.repo.list()
        self.assertEqual([a.name for a in accounts], ["step 1", "Demo Beta", "Demo Gamma"])  # step 1 réagit en premier
        step1, beta, gamma = accounts
        self.assertEqual((step1.live, step1.profile, step1.badge), (True, "ftmo_challenge", "[LIVE]"))
        self.assertEqual((step1.max_daily_drawdown_pct, step1.max_risk_per_trade_pct), (4.5, 3.0))  # 9.99 / 4 % ramenés au plafond
        self.assertEqual((beta.live, beta.profile, beta.max_risk_per_trade_pct, beta.max_daily_drawdown_pct), (False, "demo", 4.99, 9.99))
        self.assertEqual((gamma.enabled, gamma.terminal_path, gamma.max_risk_per_trade_pct), (False, "C:/MT5/terminal64.exe", 2.0))
        self.assertEqual(len(report.imported), 3)
        self.assertEqual(len(report.warnings), 2)
        self.assertEqual(self.repo.get(111, with_secrets=True).password, "pw1")

    def test_source_file_is_never_modified(self):
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.repo.import_legacy(self.path)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)

    def test_non_ftmo_real_accounts_get_the_personal_live_profile_and_strict_caps(self):
        data = self.LEGACY + [
            {"name": "other broker", "login": 444, "password": "x", "server": "Exness-Real", "enabled": True,
             "max_daily_drawdown_pct": 9.99, "max_risk_per_trade": 0.0499},
        ]
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.repo.import_legacy(self.path)
        other = self.repo.get(444)
        self.assertEqual((other.live, other.profile, other.max_daily_drawdown_pct, other.max_risk_per_trade_pct),
                         (True, "personal_live", 4.5, 3.0))

    def test_unusable_accounts_are_skipped_with_a_reason(self):
        data = self.LEGACY + [
            {"name": "demo-named live?", "login": 444, "password": "x", "server": "Broker-Demo", "enabled": True},
            {"name": "broken", "login": "abc", "password": "x", "server": "FTMO-Server"},
            {"name": "no server", "login": 555},
        ]
        self.path.write_text(json.dumps(data), encoding="utf-8")
        report = self.repo.import_legacy(self.path)
        self.assertEqual(len(report.imported), 4)  # un serveur « Demo » est importé comme compte démo
        self.assertEqual(len(report.skipped), 2)
        self.assertEqual(self.repo.get(444).profile, "demo")
        self.assertEqual(self.repo.count(), 4)

    def test_bootstrap_runs_only_when_the_database_is_empty(self):
        self.assertIsNotNone(self.repo.bootstrap_from_legacy(self.path))
        self.assertIsNone(self.repo.bootstrap_from_legacy(self.path))
        self.assertEqual(self.repo.count(), 3)

    def test_bootstrap_without_a_file_does_nothing(self):
        self.assertIsNone(self.repo.bootstrap_from_legacy(Path(self.tmp.name) / "missing.json"))

    def test_imported_accounts_pass_the_blocking_validation(self):
        self.repo.import_legacy(self.path)
        self.assertEqual([a.login for a in self.repo.load_active()], [111, 222])

    def test_non_list_file_is_rejected(self):
        self.path.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.repo.import_legacy(self.path)


if __name__ == "__main__":
    unittest.main()
