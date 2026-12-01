"""Ports de persistance utilisés par le moteur (implémentés par le paquet storage, sans import croisé)."""
from __future__ import annotations

from typing import Any, Protocol

from v2.core.models import OrderRequest, OrderResult, RiskState, TrackedTrade


class SignalLog(Protocol):
    def register(
        self, signal_id: str, source: str, message_id: int | None, raw_text: str, received_at: float
    ) -> bool:
        """Enregistre le signal ; False si (source, message_id) a déjà été traité (déduplication)."""

    def set_status(self, signal_id: str, status: str, detail: str = "") -> None: ...


class OrderLog(Protocol):
    def record(self, signal_id: str, login: int, label: str, request: OrderRequest, result: OrderResult) -> None: ...


class TradeStore(Protocol):
    def add(self, trade: TrackedTrade) -> TrackedTrade:
        """Insère le trade et retourne la copie avec son identifiant."""

    def save(self, trade: TrackedTrade) -> None: ...

    def close(self, trade_id: int, closed_at: float, reason: str = "") -> None: ...

    def list_open(self) -> list[TrackedTrade]: ...


class RiskStore(Protocol):
    def get(self, login: int) -> RiskState | None: ...

    def save(self, state: RiskState) -> None: ...

    def record_equity(self, login: int, ts: float, equity: float, balance: float) -> None: ...


class SnapshotSink(Protocol):
    def save(self, **record: Any) -> Any:
        """Enregistre un snapshot de marché (bougies) ; ne doit jamais lever."""


class Storage(Protocol):
    signals: SignalLog
    orders: OrderLog
    trades: TradeStore
    risk: RiskStore
    snapshots: SnapshotSink
