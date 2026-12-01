"""Bus d'événements thread-safe : découple totalement le moteur de l'interface, des logs et de l'audit."""
from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

logger = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class Event:
    ts: float = field(default_factory=time.time)


@dataclass(frozen=True, kw_only=True)
class SignalReceived(Event):
    signal_id: str
    summary: str = ""


@dataclass(frozen=True, kw_only=True)
class SignalDuplicate(Event):
    signal_id: str


@dataclass(frozen=True, kw_only=True)
class SignalRejected(Event):
    signal_id: str
    reason: str


@dataclass(frozen=True, kw_only=True)
class RiskRejected(Event):
    signal_id: str
    login: int
    account: str
    reason: str


@dataclass(frozen=True, kw_only=True)
class OrderResultEvent(Event):
    signal_id: str
    login: int
    account: str
    label: str
    ok: bool
    ticket: int = 0
    lots: float = 0.0
    price: float = 0.0
    retcode: int = 0
    message: str = ""


@dataclass(frozen=True, kw_only=True)
class TradeOpened(Event):
    signal_id: str
    login: int
    account: str
    symbol: str
    ticket_tp1: int
    ticket_tp2: int = 0
    deferred: int = 0


@dataclass(frozen=True, kw_only=True)
class TradeUpdated(Event):
    login: int
    account: str
    message: str
    level: str = "INFO"


@dataclass(frozen=True, kw_only=True)
class TradeClosed(Event):
    login: int
    account: str
    ticket_tp1: int
    reason: str = ""


@dataclass(frozen=True, kw_only=True)
class WorkerFailed(Event):
    login: int
    account: str
    error: str


@dataclass(frozen=True, kw_only=True)
class SlUpdated(Event):
    login: int
    account: str
    new_sl: float
    updated: int
    failed: int = 0


@dataclass(frozen=True, kw_only=True)
class EmergencyCompleted(Event):
    closed: int
    cancelled: int
    failed: int


@dataclass(frozen=True, kw_only=True)
class MarketUpdated(Event):
    """Cours du flux public (Yahoo Finance) pour l'en-tête ; jamais issu de MT5."""

    symbol: str
    online: bool
    price: float | None = None
    week_high: float | None = None
    week_low: float | None = None
    source: str = ""  # ex: "Yahoo GC=F" (contrat à terme, distinct du prix spot du courtier)


Handler = Callable[[Event], None]


class EventBus:
    """Publication synchrone dans le thread émetteur ; les erreurs d'un abonné n'affectent ni les autres ni le moteur.

    Pour une interface Tkinter, utiliser `queue()` : l'UI vide la file dans son propre thread.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subs: list[tuple[tuple[type[Event], ...], Handler]] = []

    def subscribe(self, handler: Handler, *types: type[Event]) -> Callable[[], None]:
        """Abonne `handler` (à tous les événements si `types` est vide) ; retourne la fonction de désabonnement."""
        entry = (types, handler)
        with self._lock:
            self._subs.append(entry)

        def unsubscribe() -> None:
            with self._lock:
                if entry in self._subs:
                    self._subs.remove(entry)

        return unsubscribe

    def queue(self, *types: type[Event], maxsize: int = 1000) -> tuple["queue.Queue[Event]", Callable[[], None]]:
        """File d'événements pour un consommateur dans un autre thread ; les plus anciens sont éliminés si elle déborde."""
        q: "queue.Queue[Event]" = queue.Queue(maxsize=maxsize)

        def put(event: Event) -> None:
            while True:
                try:
                    q.put_nowait(event)
                    return
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass

        return q, self.subscribe(put, *types)

    def publish(self, event: Event) -> None:
        with self._lock:
            subs = list(self._subs)
        for types, handler in subs:
            if types and not isinstance(event, types):
                continue
            try:
                handler(event)
            except Exception:
                logger.exception("Abonné d'événements en erreur pour %s", type(event).__name__)
