"""Package storage : persistance SQLite (WAL) des comptes, signaux, ordres, trades suivis et état du risque."""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from v2.storage.accounts import AccountRepository
from v2.storage.db import Database
from v2.storage.records import OrderRepository, RiskRepository, SignalRepository
from v2.storage.secrets import SecretStore, SqliteSecretStore, default_secret_store, migrate_secrets_to_keyring
from v2.storage.snapshots import SnapshotStore
from v2.storage.trades import TradeRepository


class SqliteStorage:
    """Façade qui respecte le port `v2.core.ports.Storage`.

    `secrets_factory` : `default_secret_store` pour utiliser le Gestionnaire d'identifiants Windows
    (repli SQLite si absent) ; par défaut, secrets dans la base (tests). Les snapshots de marché vivent dans
    `snapshots/` à côté de la base (désactivés pour une base en mémoire, sauf `snapshots_dir` explicite).
    """

    def __init__(
        self, path: str | Path = ":memory:", *, secrets_factory: Callable[[Database], SecretStore] | None = None,
        snapshots_dir: Path | str | None = None,
    ) -> None:
        self.db = Database(path)
        self.secrets: SecretStore = secrets_factory(self.db) if secrets_factory else SqliteSecretStore(self.db)
        self.accounts = AccountRepository(self.db, self.secrets)
        self.signals = SignalRepository(self.db)
        self.orders = OrderRepository(self.db)
        self.trades = TradeRepository(self.db)
        self.risk = RiskRepository(self.db)
        if snapshots_dir is None and str(path) != ":memory:":
            snapshots_dir = Path(path).parent / "snapshots"
        self.snapshots = SnapshotStore(snapshots_dir)

    def migrate_secrets(self) -> int:
        """Déplace les anciens secrets de la base vers keyring (sans effet si keyring est absent)."""
        return migrate_secrets_to_keyring(self.secrets, self.db)

    def close(self) -> None:
        self.db.close()


__all__ = ["SqliteStorage", "Database", "AccountRepository", "default_secret_store"]
