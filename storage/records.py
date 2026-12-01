"""Journal des signaux (déduplication persistée), des ordres (audit) et état journalier du risque."""
from __future__ import annotations

import sqlite3
import time

from v2.core.models import OrderRequest, OrderResult, RiskState
from v2.storage.db import Database


class SignalRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def register(
        self, signal_id: str, source: str, message_id: int | None, raw_text: str, received_at: float
    ) -> bool:
        """False si (source, message_id) ou signal_id existe déjà : le signal ne doit pas être rejoué."""
        try:
            self._db.execute(
                "INSERT INTO signals(signal_id, source, message_id, received_at, raw_text) VALUES (?,?,?,?,?)",
                (signal_id, source, message_id, received_at, raw_text),
            )
            return True
        except sqlite3.IntegrityError:
            return False

    def set_status(self, signal_id: str, status: str, detail: str = "") -> None:
        self._db.execute("UPDATE signals SET status=?, detail=? WHERE signal_id=?", (status, detail, signal_id))

    def status(self, signal_id: str) -> tuple[str, str] | None:
        row = self._db.one("SELECT status, detail FROM signals WHERE signal_id=?", (signal_id,))
        return (row["status"], row["detail"]) if row else None

    def seen(self, source: str, message_id: int) -> bool:
        return self._db.one("SELECT 1 FROM signals WHERE source=? AND message_id=?", (source, message_id)) is not None

    def recent(self, limit: int = 200) -> list[dict]:
        """Derniers signaux reçus (plus récent d'abord) pour le journal d'audit de l'interface."""
        return [dict(r) for r in self._db.rows(
            "SELECT signal_id, source, message_id, received_at, status, detail, raw_text FROM signals "
            "ORDER BY received_at DESC, rowid DESC LIMIT ?", (limit,))]


class OrderRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def record(self, signal_id: str, login: int, label: str, request: OrderRequest, result: OrderResult) -> None:
        self._db.execute(
            "INSERT INTO orders(signal_id, account_login, label, symbol, side, kind, lots, price, stop_loss, "
            "take_profit, ok, ticket, fill_price, retcode, message, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                signal_id, login, label, request.symbol, request.side.value, request.kind.value, request.lots,
                request.price, request.stop_loss, request.take_profit, int(result.ok), result.ticket,
                result.price, result.retcode, result.message, time.time(),
            ),
        )

    def for_signal(self, signal_id: str) -> list[dict]:
        return [dict(r) for r in self._db.rows("SELECT * FROM orders WHERE signal_id=? ORDER BY id", (signal_id,))]

    def recent(self, limit: int = 200, login: int | None = None) -> list[dict]:
        """Derniers ordres (plus récent d'abord), éventuellement d'un seul compte."""
        where, params = ("WHERE account_login=?", (login, limit)) if login else ("", (limit,))
        return [dict(r) for r in self._db.rows(f"SELECT * FROM orders {where} ORDER BY id DESC LIMIT ?", params)]


class RiskRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, login: int) -> RiskState | None:
        row = self._db.one("SELECT * FROM risk_state WHERE login=?", (login,))
        if row is None:
            return None
        return RiskState(login, row["server_date"], row["start_of_day_equity"], bool(row["daily_lockout"]))

    def save(self, state: RiskState) -> None:
        self._db.execute(
            "INSERT INTO risk_state(login, server_date, start_of_day_equity, daily_lockout) VALUES (?,?,?,?) "
            "ON CONFLICT(login) DO UPDATE SET server_date=excluded.server_date, "
            "start_of_day_equity=excluded.start_of_day_equity, daily_lockout=excluded.daily_lockout",
            (state.login, state.server_date, state.start_of_day_equity, int(state.daily_lockout)),
        )

    def record_equity(self, login: int, ts: float, equity: float, balance: float) -> None:
        """Point de l'historique d'équité (un par signal traité sur le compte)."""
        self._db.execute("INSERT INTO equity_snapshots(login, ts, equity, balance) VALUES (?,?,?,?)",
                         (login, ts, equity, balance))

    def equity_history(self, login: int, limit: int = 500) -> list[tuple[float, float, float]]:
        """(horodatage, équité, solde) des `limit` derniers points, dans l'ordre chronologique."""
        rows = self._db.rows("SELECT ts, equity, balance FROM equity_snapshots WHERE login=? "
                             "ORDER BY ts DESC, id DESC LIMIT ?", (login, limit))
        return [(r["ts"], r["equity"], r["balance"]) for r in reversed(rows)]
