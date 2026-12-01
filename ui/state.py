"""État de l'interface : logique pure (aucun import de Tk) donc testable sans fenêtre."""
from __future__ import annotations

import random
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Iterable

from v2.core import events as ev

MAX_LOG_LINES = 2000
ALERT_TIMEOUT_S = 30.0

# Matrice 4 colonnes x 3 lignes du Data Cascade : clés des labels pré-alloués.
CASCADE_LAYOUT: tuple[tuple[str, ...], ...] = (
    ("price", "feed", "spread", "cpu"),
    ("accounts", "high", "low", "mem"),
    ("trades", "risk", "telegram", "flux"),
)
CASCADE_KEYS = tuple(key for row in CASCADE_LAYOUT for key in row)


class AlertTracker:
    """Alerte 02-ALERT : déclenchée par une erreur, revient au nominal après `timeout_s` sans nouvelle erreur."""

    def __init__(self, timeout_s: float = ALERT_TIMEOUT_S, clock: Callable[[], float] = time.monotonic) -> None:
        self._timeout_s, self._clock = timeout_s, clock
        self._since: float | None = None
        self.level = ""

    @staticmethod
    def level_of(event: ev.Event) -> str:
        """Niveau d'alerte d'un événement ('' s'il ne doit pas déclencher d'alerte)."""
        if isinstance(event, ev.WorkerFailed):
            return "ERROR"
        if isinstance(event, ev.TradeUpdated) and event.level in ("ERROR", "CRITICAL"):
            return event.level
        if isinstance(event, ev.EmergencyCompleted) and event.failed:
            return "CRITICAL"
        return ""

    def on_event(self, event: ev.Event) -> bool:
        """True si l'événement déclenche (ou prolonge) une alerte."""
        level = self.level_of(event)
        if not level:
            return False
        self.level, self._since = level, self._clock()
        return True

    def on_log(self, levelname: str) -> bool:
        if levelname not in ("ERROR", "CRITICAL"):
            return False
        self.level, self._since = levelname, self._clock()
        return True

    @property
    def active(self) -> bool:
        if self._since is None:
            return False
        if self._clock() - self._since >= self._timeout_s:
            self.clear()
            return False
        return True

    def clear(self) -> None:
        self._since, self.level = None, ""


class LogBuffer:
    """Tampon circulaire des lignes de log (2000 max) : la console ne grossit jamais sans limite."""

    def __init__(self, max_lines: int = MAX_LOG_LINES) -> None:
        self._lines: deque[tuple[str, str]] = deque(maxlen=max_lines)
        self.max_lines = max_lines

    def add(self, level: str, text: str) -> None:
        self._lines.append((level, text))

    def extend(self, items: Iterable[tuple[str, str]]) -> None:
        self._lines.extend(items)

    def clear(self) -> None:
        self._lines.clear()

    @property
    def lines(self) -> list[tuple[str, str]]:
        return list(self._lines)

    def __len__(self) -> int:
        return len(self._lines)


@dataclass
class CascadeInputs:
    price: float | None = None
    week_high: float | None = None
    week_low: float | None = None
    market_online: bool = False
    market_source: str = "GC=F"
    accounts_active: int = 0
    accounts_live: int = 0
    tracked_trades: int = 0
    risk_mode: str = "STANDARD"
    telegram: str = "IDLE"  # IDLE | LISTENING | STOPPING
    cpu: int | None = None
    mem: int | None = None


class CascadeModel:
    """Calcule les 12 textes du Data Cascade ; l'interface ne fait que les copier dans ses labels pré-alloués."""

    def __init__(self, rng: Callable[[], str] | None = None) -> None:
        self._rng = rng or (lambda: random.choice("01"))

    def render(self, s: CascadeInputs) -> dict[str, str]:
        def price(value: float | None) -> str:
            return f"{value:.2f}" if s.market_online and value is not None else "--.--"

        live = f" ({s.accounts_live} LIVE)" if s.accounts_live else ""
        status = {"LISTENING": "LISTENING", "STOPPING": "STOPPING"}.get(s.telegram, "IDLE")
        return {
            "price": f"{s.market_source} // {price(s.price)}",
            "feed": "YAHOO // ONLINE" if s.market_online else "YAHOO // OFFLINE",
            "spread": "SPREAD // ON TRADE",  # lu sur le terminal au moment du signal, jamais en continu
            "cpu": f"CPU // {s.cpu:02d}%" if s.cpu is not None else "CPU // --",
            "accounts": f"MT5 ACCTS // {s.accounts_active}{live}",
            "high": f"W-HIGH // {price(s.week_high)}",
            "low": f"W-LOW // {price(s.week_low)}",
            "mem": f"MEM // {s.mem:02d}%" if s.mem is not None else "MEM // --",
            "trades": f"TRACKED // {s.tracked_trades}",
            "risk": f"RISK // {s.risk_mode}",
            "telegram": f"TELEGRAM // {status}",
            "flux": "FLUX // " + "".join(self._rng() for _ in range(10)),
        }
