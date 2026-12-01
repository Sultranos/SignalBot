"""Comptes : CRUD avec badge `live` explicite, validation bloquante et import de l'ancien accounts.json.

Les mots de passe sont stockés dans une table séparée (`account_secrets`) : ils ne sortent jamais d'un
listage ordinaire. (Étape ultérieure possible : les confier au Gestionnaire d'identifiants Windows.)
"""
from __future__ import annotations

import dataclasses
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from v2.config.profiles import (
    AccountValidationError, clamp_to_profile, default_profile, infer_live, validate_account,
)
from v2.core.models import AccountConfig
from v2.storage.db import Database
from v2.storage.secrets import SecretStore, SqliteSecretStore
logger = logging.getLogger(__name__)

LEGACY_ACCOUNTS_FILE = Path(__file__).resolve().parent.parent.parent / "accounts.json"
_COLUMNS = (
    "login", "name", "server", "live", "profile", "max_daily_drawdown_pct", "max_risk_per_trade_pct",
    "magic_number", "enabled", "terminal_path",
)


@dataclass
class ImportReport:
    imported: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


class AccountRepository:
    def __init__(self, db: Database, secrets: SecretStore | None = None) -> None:
        self._db = db
        self._secrets: SecretStore = secrets or SqliteSecretStore(db)

    # ------------------------------------------------------------------ lecture

    def list(self, *, enabled_only: bool = False, with_secrets: bool = False) -> list[AccountConfig]:
        """Comptes dans l'ordre de réaction (le premier de la liste réagit en premier)."""
        where = "WHERE enabled=1" if enabled_only else ""
        rows = self._db.rows(f"SELECT * FROM accounts {where} ORDER BY position, login")
        return [self._to_account(row, with_secrets) for row in rows]

    def get(self, login: int, *, with_secrets: bool = False) -> AccountConfig | None:
        row = self._db.one("SELECT * FROM accounts WHERE login=?", (login,))
        return self._to_account(row, with_secrets) if row else None

    def count(self) -> int:
        return int(self._db.one("SELECT COUNT(*) AS n FROM accounts")["n"])

    def load_active(self) -> list[AccountConfig]:
        """Comptes activés AVEC mot de passe, après validation bloquante : un seul compte invalide interdit le démarrage."""
        accounts = self.list(enabled_only=True, with_secrets=True)
        problems = [f"[{a.name}] {p}" for a in accounts for p in validate_account(a)]
        problems += [f"[{a.name}] mot de passe manquant" for a in accounts if not a.password]
        if problems:
            raise AccountValidationError(problems)
        return accounts

    # ------------------------------------------------------------------ écriture

    def upsert(self, account: AccountConfig, password: str | None = None, position: int | None = None) -> None:
        """Crée ou met à jour un compte après validation (AccountValidationError si invalide)."""
        problems = validate_account(account)
        secret = password if password is not None else account.password
        if not secret and not self._secrets.has(account.login):
            problems.append("mot de passe requis pour un nouveau compte")
        if problems:
            raise AccountValidationError(problems)

        values = (
            account.login, account.name, account.server, int(account.live), account.profile,
            account.max_daily_drawdown_pct, account.max_risk_per_trade_pct, account.magic_number,
            int(account.enabled), account.terminal_path,
        )
        with self._db.transaction():
            current = self._db.one("SELECT position FROM accounts WHERE login=?", (account.login,))
            if position is None:
                position = current["position"] if current else self._next_position()
            self._db.execute(
                f"INSERT INTO accounts({', '.join(_COLUMNS)}, position) VALUES ({','.join('?' * (len(_COLUMNS) + 1))}) "
                f"ON CONFLICT(login) DO UPDATE SET " + ", ".join(f"{c}=excluded.{c}" for c in _COLUMNS[1:] + ("position",)),
                values + (position,),
            )
            if secret:
                self._secrets.set(account.login, secret)

    def delete(self, login: int) -> None:
        self._db.execute("DELETE FROM accounts WHERE login=?", (login,))
        self._secrets.delete(login)

    def set_enabled(self, login: int, enabled: bool) -> None:
        self._db.execute("UPDATE accounts SET enabled=? WHERE login=?", (int(enabled), login))

    def reorder(self, logins: Sequence[int]) -> None:
        """Les comptes listés passent en tête dans cet ordre ; les autres suivent dans leur ordre actuel."""
        remaining = [a.login for a in self.list() if a.login not in logins]
        with self._db.transaction():
            for index, login in enumerate([*logins, *remaining]):
                self._db.execute("UPDATE accounts SET position=? WHERE login=?", (index, login))

    # ------------------------------------------------------------------ import V1

    def bootstrap_from_legacy(self, path: Path = LEGACY_ACCOUNTS_FILE) -> ImportReport | None:
        """Importe l'ancien accounts.json une seule fois, quand la base ne contient encore aucun compte."""
        if self.count() > 0 or not Path(path).is_file():
            return None
        return self.import_legacy(path)

    def import_legacy(self, path: Path) -> ImportReport:
        """Importe l'ordre et les réglages de la V1. Le fichier source n'est jamais modifié.

        `live` est déduit du serveur (tout serveur sans 'demo' est traité comme réel) et les limites sont
        ramenées au plafond du profil. Un compte qui reste invalide est ignoré (listé dans `skipped`).
        """
        report = ImportReport()
        data: Any = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("accounts.json doit contenir une liste de comptes")
        for index, raw in enumerate(item for item in data if isinstance(item, dict)):
            label = str(raw.get("name") or raw.get("login", "?"))
            try:
                server = str(raw["server"]).strip()
                live = infer_live(server)
                account = AccountConfig.from_mapping({
                    "login": raw["login"], "name": raw.get("name"), "server": server, "live": live,
                    "profile": default_profile(live, server),
                    "max_daily_drawdown_pct": raw.get("max_daily_drawdown_pct", 9.99),
                    "max_risk_per_trade_pct": round(float(raw.get("max_risk_per_trade", 0.0499)) * 100, 6),  # V1 : fraction
                    "magic_number": raw.get("magic_number", 123456), "enabled": raw.get("enabled", False),
                    "terminal_path": raw.get("path"), "password": raw.get("password", ""),
                })
                account, changes = clamp_to_profile(account)
                report.warnings += [f"[{label}] {c}" for c in changes]
                self.upsert(account, position=index)
                report.imported.append(f"{label} {account.badge}")
            except (KeyError, ValueError) as exc:
                report.skipped.append(f"[{label}] {exc}")
        for message in report.warnings + report.skipped:
            logger.warning("Import des comptes V1 : %s", message)
        return report

    # ------------------------------------------------------------------ interne

    def _next_position(self) -> int:
        return int(self._db.one("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM accounts")["p"])

    def _to_account(self, row: Any, with_secrets: bool) -> AccountConfig:
        data = {c: row[c] for c in _COLUMNS}
        data["live"] = bool(data["live"])
        data["enabled"] = bool(data["enabled"])
        account = AccountConfig.from_mapping(data)
        if with_secrets:
            account = dataclasses.replace(account, password=self._secrets.get(account.login) or "")
        return account
