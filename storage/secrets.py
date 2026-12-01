"""Stockage des mots de passe MT5 : Gestionnaire d'identifiants Windows (keyring), avec repli propre.

`default_secret_store` retourne keyring si un vrai backend est disponible, avec la table SQLite en repli
(lecture des anciens secrets, écriture si keyring échoue). `migrate_secrets_to_keyring` déplace les secrets
déjà présents en base vers keyring puis les efface de la base.
"""
from __future__ import annotations

import logging
from typing import Any, Protocol

from v2.storage.db import Database

logger = logging.getLogger(__name__)

SERVICE_NAME = "signalbot-v2"


class SecretStoreError(RuntimeError):
    pass


class SecretStore(Protocol):
    def get(self, login: int) -> str | None: ...

    def set(self, login: int, password: str) -> None: ...

    def delete(self, login: int) -> None: ...

    def has(self, login: int) -> bool: ...


class SqliteSecretStore:
    """Repli : table `account_secrets` (en clair dans la base locale, hors dépôt Git)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, login: int) -> str | None:
        row = self._db.one("SELECT password FROM account_secrets WHERE login=?", (login,))
        return row["password"] if row else None

    def set(self, login: int, password: str) -> None:
        self._db.execute(
            "INSERT INTO account_secrets(login, password) VALUES (?,?) "
            "ON CONFLICT(login) DO UPDATE SET password=excluded.password", (login, password),
        )

    def delete(self, login: int) -> None:
        self._db.execute("DELETE FROM account_secrets WHERE login=?", (login,))

    def has(self, login: int) -> bool:
        return self.get(login) is not None


class KeyringSecretStore:
    def __init__(self, keyring_module: Any = None, service: str = SERVICE_NAME) -> None:
        if keyring_module is None:
            import keyring as keyring_module  # type: ignore[no-redef]
        self._kr, self._service = keyring_module, service

    def get(self, login: int) -> str | None:
        try:
            return self._kr.get_password(self._service, str(login))
        except Exception as exc:
            raise SecretStoreError(f"lecture keyring impossible : {exc}") from exc

    def set(self, login: int, password: str) -> None:
        try:
            self._kr.set_password(self._service, str(login), password)
        except Exception as exc:
            raise SecretStoreError(f"écriture keyring impossible : {exc}") from exc

    def delete(self, login: int) -> None:
        try:
            self._kr.delete_password(self._service, str(login))
        except Exception as exc:
            if type(exc).__name__ != "PasswordDeleteError":  # secret déjà absent : rien à faire
                raise SecretStoreError(f"suppression keyring impossible : {exc}") from exc

    def has(self, login: int) -> bool:
        return self.get(login) is not None


class ChainedSecretStore:
    """keyring d'abord ; la base sert de repli (secrets non encore migrés, ou keyring en panne)."""

    def __init__(self, primary: SecretStore, fallback: SecretStore) -> None:
        self.primary, self.fallback = primary, fallback

    def get(self, login: int) -> str | None:
        try:
            value = self.primary.get(login)
        except SecretStoreError:
            logger.warning("keyring illisible : lecture du repli SQLite", exc_info=True)
            value = None
        return value if value is not None else self.fallback.get(login)

    def set(self, login: int, password: str) -> None:
        try:
            self.primary.set(login, password)
        except SecretStoreError:
            logger.warning("keyring indisponible : le secret du compte %s reste dans la base locale", login)
            self.fallback.set(login, password)
            return
        self.fallback.delete(login)  # une seule copie : jamais deux versions du secret

    def delete(self, login: int) -> None:
        self.fallback.delete(login)
        try:
            self.primary.delete(login)
        except SecretStoreError:
            logger.warning("keyring indisponible : suppression du compte %s non répercutée", login, exc_info=True)

    def has(self, login: int) -> bool:
        return self.get(login) is not None


def keyring_available(keyring_module: Any = None) -> bool:
    """True si un vrai backend keyring est actif (pas le backend « fail » ni absent)."""
    try:
        if keyring_module is None:
            import keyring as keyring_module  # type: ignore[no-redef]
        backend = keyring_module.get_keyring()
    except Exception:
        return False
    return getattr(backend, "priority", 0) > 0 and "fail" not in type(backend).__module__


def default_secret_store(db: Database, keyring_module: Any = None) -> SecretStore:
    fallback = SqliteSecretStore(db)
    if not keyring_available(keyring_module):
        logger.warning("keyring indisponible : mots de passe conservés dans la base locale (repli)")
        return fallback
    return ChainedSecretStore(KeyringSecretStore(keyring_module), fallback)


def migrate_secrets_to_keyring(store: SecretStore, db: Database) -> int:
    """Déplace les secrets de la base vers keyring (vérifiés avant effacement) ; retourne le nombre migré."""
    if not isinstance(store, ChainedSecretStore):
        return 0
    migrated = 0
    for row in db.rows("SELECT login, password FROM account_secrets"):
        login, password = row["login"], row["password"]
        try:
            store.primary.set(login, password)
            if store.primary.get(login) != password:
                raise SecretStoreError("relecture différente de la valeur écrite")
        except SecretStoreError:
            logger.warning("Migration du secret du compte %s impossible : conservé dans la base", login, exc_info=True)
            continue
        store.fallback.delete(login)
        migrated += 1
    if migrated:
        logger.info("%d mot(s) de passe migré(s) vers le Gestionnaire d'identifiants Windows", migrated)
    return migrated
