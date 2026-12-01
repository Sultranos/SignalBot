import logging
import unittest

from v2.storage import SqliteStorage, default_secret_store
from v2.storage.secrets import (
    ChainedSecretStore, KeyringSecretStore, SecretStoreError, SqliteSecretStore, keyring_available,
    migrate_secrets_to_keyring,
)
from v2.tests.fakes import make_account


class PasswordDeleteError(Exception):
    pass


def add_account_rows(storage, *logins):
    """Lignes minimales dans `accounts` (la table des secrets référence le compte)."""
    for login in logins:
        storage.db.execute(
            "INSERT INTO accounts(login, name, server, live, profile, max_daily_drawdown_pct, max_risk_per_trade_pct) "
            "VALUES (?, 'a', 'MetaQuotes-Demo', 0, 'demo', 5, 2)", (login,))


class FakeBackend:
    priority = 5


class FailBackend:
    priority = 0


FailBackend.__module__ = "keyring.backends.fail"


class FakeKeyring:
    """Remplace le module `keyring` : le vrai Gestionnaire d'identifiants n'est jamais touché par les tests."""

    def __init__(self, backend=None, broken=False):
        self.vault: dict[tuple[str, str], str] = {}
        self.backend = backend or FakeBackend()
        self.broken = broken
        self.corrupt_reads = False

    def get_keyring(self):
        return self.backend

    def _check(self):
        if self.broken:
            raise RuntimeError("coffre verrouillé")

    def get_password(self, service, user):
        self._check()
        value = self.vault.get((service, user))
        return value + "?" if (value and self.corrupt_reads) else value

    def set_password(self, service, user, password):
        self._check()
        self.vault[(service, user)] = password

    def delete_password(self, service, user):
        self._check()
        if (service, user) not in self.vault:
            raise PasswordDeleteError("absent")
        del self.vault[(service, user)]


class KeyringAvailabilityTests(unittest.TestCase):
    def test_real_backend_is_available(self):
        self.assertTrue(keyring_available(FakeKeyring()))

    def test_fail_backend_or_zero_priority_is_unavailable(self):
        self.assertFalse(keyring_available(FakeKeyring(backend=FailBackend())))

    def test_missing_or_broken_module_is_unavailable(self):
        class Broken:
            def get_keyring(self):
                raise RuntimeError

        self.assertFalse(keyring_available(Broken()))


class KeyringStoreTests(unittest.TestCase):
    def setUp(self):
        self.kr = FakeKeyring()
        self.store = KeyringSecretStore(self.kr)

    def test_roundtrip_under_a_dedicated_service(self):
        self.store.set(123, "pw")
        self.assertEqual(self.store.get(123), "pw")
        self.assertTrue(self.store.has(123))
        self.assertEqual(list(self.kr.vault), [("signalbot-v2", "123")])

    def test_missing_secret(self):
        self.assertIsNone(self.store.get(1))
        self.assertFalse(self.store.has(1))

    def test_deleting_a_missing_secret_is_harmless(self):
        self.store.delete(1)
        self.store.set(1, "x")
        self.store.delete(1)
        self.assertIsNone(self.store.get(1))

    def test_backend_errors_are_wrapped(self):
        self.kr.broken = True
        for call in (lambda: self.store.get(1), lambda: self.store.set(1, "x"), lambda: self.store.delete(1)):
            with self.assertRaises(SecretStoreError):
                call()


class ChainedStoreTests(unittest.TestCase):
    def setUp(self):
        self.storage = SqliteStorage()
        self.addCleanup(self.storage.close)
        add_account_rows(self.storage, 1)
        self.kr = FakeKeyring()
        self.sqlite = SqliteSecretStore(self.storage.db)
        self.store = ChainedSecretStore(KeyringSecretStore(self.kr), self.sqlite)

    def test_new_secret_goes_to_keyring_and_never_to_the_database(self):
        self.store.set(1, "pw")
        self.assertEqual(self.store.get(1), "pw")
        self.assertIsNone(self.sqlite.get(1))
        self.assertEqual(len(self.kr.vault), 1)

    def test_legacy_secret_in_the_database_is_still_readable(self):
        self.sqlite.set(1, "legacy")
        self.assertEqual(self.store.get(1), "legacy")

    def test_updating_a_legacy_secret_moves_it_to_keyring(self):
        self.sqlite.set(1, "legacy")
        self.store.set(1, "new")
        self.assertEqual((self.kr.vault[("signalbot-v2", "1")], self.sqlite.get(1)), ("new", None))

    def test_broken_keyring_falls_back_to_the_database_with_a_warning(self):
        self.kr.broken = True
        with self.assertLogs("v2.storage.secrets", level=logging.WARNING):
            self.store.set(1, "pw")
        self.assertEqual(self.store.get(1), "pw")
        self.assertEqual(self.sqlite.get(1), "pw")

    def test_delete_removes_every_copy(self):
        self.sqlite.set(1, "a")
        self.kr.vault[("signalbot-v2", "1")] = "b"
        self.store.delete(1)
        self.assertEqual((self.store.get(1), self.sqlite.get(1), self.kr.vault), (None, None, {}))


class DefaultStoreTests(unittest.TestCase):
    def test_keyring_is_used_when_available(self):
        storage = SqliteStorage()
        self.addCleanup(storage.close)
        self.assertIsInstance(default_secret_store(storage.db, FakeKeyring()), ChainedSecretStore)

    def test_clean_fallback_when_keyring_is_absent(self):
        storage = SqliteStorage()
        self.addCleanup(storage.close)
        with self.assertLogs("v2.storage.secrets", level=logging.WARNING):
            store = default_secret_store(storage.db, FakeKeyring(backend=FailBackend()))
        add_account_rows(storage, 1)
        self.assertIsInstance(store, SqliteSecretStore)
        store.set(1, "pw")
        self.assertEqual(store.get(1), "pw")


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.kr = FakeKeyring()
        self.storage = SqliteStorage(secrets_factory=lambda db: default_secret_store(db, self.kr))
        self.addCleanup(self.storage.close)
        add_account_rows(self.storage, 1, 2)
        self.legacy = SqliteSecretStore(self.storage.db)

    def test_secrets_move_to_keyring_and_leave_the_database(self):
        self.legacy.set(1, "pw1")
        self.legacy.set(2, "pw2")
        self.assertEqual(self.storage.migrate_secrets(), 2)
        self.assertEqual(self.storage.db.rows("SELECT * FROM account_secrets"), [])
        self.assertEqual({k[1]: v for k, v in self.kr.vault.items()}, {"1": "pw1", "2": "pw2"})
        self.assertEqual(self.storage.secrets.get(1), "pw1")

    def test_migration_is_idempotent(self):
        self.legacy.set(1, "pw1")
        self.storage.migrate_secrets()
        self.assertEqual(self.storage.migrate_secrets(), 0)

    def test_failed_verification_keeps_the_database_copy(self):
        self.legacy.set(1, "pw1")
        self.kr.corrupt_reads = True
        with self.assertLogs("v2.storage.secrets", level=logging.WARNING):
            self.assertEqual(self.storage.migrate_secrets(), 0)
        self.assertEqual(self.legacy.get(1), "pw1")

    def test_broken_keyring_keeps_every_secret_in_the_database(self):
        self.legacy.set(1, "pw1")
        self.kr.broken = True
        with self.assertLogs("v2.storage.secrets", level=logging.WARNING):
            self.assertEqual(self.storage.migrate_secrets(), 0)
        self.assertEqual(self.legacy.get(1), "pw1")

    def test_nothing_to_migrate_without_keyring(self):
        plain = SqliteStorage()
        self.addCleanup(plain.close)
        add_account_rows(plain, 1)
        SqliteSecretStore(plain.db).set(1, "pw")
        self.assertEqual(migrate_secrets_to_keyring(plain.secrets, plain.db), 0)
        self.assertEqual(plain.secrets.get(1), "pw")


class AccountPasswordPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.kr = FakeKeyring()
        self.storage = SqliteStorage(secrets_factory=lambda db: default_secret_store(db, self.kr))
        self.addCleanup(self.storage.close)
        self.repo = self.storage.accounts

    def test_password_lives_in_keyring_not_in_sqlite(self):
        self.repo.upsert(make_account(1, password="s3cret"))
        self.assertEqual(self.storage.db.rows("SELECT * FROM account_secrets"), [])
        self.assertEqual(list(self.kr.vault.values()), ["s3cret"])
        self.assertNotIn("s3cret", " ".join(str(tuple(r)) for r in self.storage.db.rows("SELECT * FROM accounts")))
        self.assertEqual(self.repo.get(1, with_secrets=True).password, "s3cret")
        self.assertEqual(self.repo.get(1).password, "")

    def test_load_active_reads_the_password_from_keyring(self):
        self.repo.upsert(make_account(1, password="pw"))
        self.assertEqual([(a.login, a.password) for a in self.repo.load_active()], [(1, "pw")])

    def test_update_without_password_keeps_the_existing_secret(self):
        self.repo.upsert(make_account(1, password="pw"))
        self.repo.upsert(make_account(1, name="renamed", password=""))
        self.assertEqual(self.repo.get(1, with_secrets=True).password, "pw")

    def test_deleting_an_account_deletes_its_secret(self):
        self.repo.upsert(make_account(1, password="pw"))
        self.repo.delete(1)
        self.assertEqual(self.kr.vault, {})

    def test_secrets_survive_a_restart(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v2.db"
            first = SqliteStorage(path, secrets_factory=lambda db: default_secret_store(db, self.kr))
            first.accounts.upsert(make_account(7, password="persisted"))
            first.close()
            second = SqliteStorage(path, secrets_factory=lambda db: default_secret_store(db, self.kr))
            self.assertEqual(second.accounts.get(7, with_secrets=True).password, "persisted")
            second.close()

    def test_legacy_import_stores_passwords_in_keyring(self):
        import json, tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.json"
            path.write_text(json.dumps([{"name": "a", "login": 5, "password": "legacy-pw", "server": "MetaQuotes-Demo",
                                         "enabled": True}]), encoding="utf-8")
            self.repo.import_legacy(path)
        self.assertEqual(self.storage.db.rows("SELECT * FROM account_secrets"), [])
        self.assertEqual(list(self.kr.vault.values()), ["legacy-pw"])


if __name__ == "__main__":
    unittest.main()
