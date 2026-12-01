"""Flux de prix Yahoo Finance (contrat à terme or GC=F) : cours, plus haut et plus bas sur 7 jours.

Aucun appel MT5 : l'en-tête reste vivant au repos sans solliciter le courtier. GC=F est un contrat à terme, son prix
diffère du spot XAUUSD du courtier (affiché comme tel dans l'interface).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import dataclass
from typing import Any, Callable
from urllib.error import URLError
from urllib.request import Request, urlopen

from v2.core import events as ev
from v2.core.events import EventBus

logger = logging.getLogger(__name__)

YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval=1d&range=7d"
DISPLAY_SYMBOL = "XAUUSD"
SOURCE_LABEL = "Yahoo GC=F"
INTERVAL_S = 10.0
TIMEOUT_S = 4.0


@dataclass(frozen=True)
class MarketSnapshot:
    online: bool = False
    price: float | None = None
    week_high: float | None = None
    week_low: float | None = None
    error: str = ""


def parse_chart(payload: dict[str, Any]) -> MarketSnapshot:
    """Extrait `regularMarketPrice`, max(high) et min(low) ; lève ValueError si les données sont inutilisables."""
    try:
        result = payload["chart"]["result"][0]
        price = float(result["meta"]["regularMarketPrice"])
        quote = result["indicators"]["quote"][0]
        highs = [float(v) for v in quote["high"] if v is not None]
        lows = [float(v) for v in quote["low"] if v is not None]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"réponse Yahoo inattendue ({type(exc).__name__}: {exc})") from exc
    if not math.isfinite(price) or price <= 0 or not highs or not lows:
        raise ValueError("cours ou extrêmes indisponibles")
    if not all(math.isfinite(v) for v in highs + lows):
        raise ValueError("extrêmes non finis")
    return MarketSnapshot(True, price, max(highs), min(lows))


def fetch_snapshot(url: str = YAHOO_URL, timeout_s: float = TIMEOUT_S,
                   opener: Callable[..., Any] = urlopen) -> MarketSnapshot:
    """Requête HTTP légère (bloquante, timeout 4 s) ; ne lève jamais : retourne un snapshot hors ligne."""
    try:
        with opener(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=timeout_s) as response:
            return parse_chart(json.load(response))
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        return MarketSnapshot(error=str(exc))


class YahooMarketFeed:
    def __init__(self, bus: EventBus, *, interval_s: float = INTERVAL_S,
                 fetch: Callable[[], MarketSnapshot] = fetch_snapshot) -> None:
        self._bus, self._interval_s, self._fetch = bus, interval_s, fetch
        self._was_online: bool | None = None

    async def run(self, stop: asyncio.Event) -> None:
        """Publie un `MarketUpdated` toutes les `interval_s` secondes jusqu'à `stop` (jamais d'exception)."""
        while not stop.is_set():
            try:
                snapshot = await asyncio.to_thread(self._fetch)
            except Exception as exc:  # une panne du flux ne doit jamais arrêter l'application
                snapshot = MarketSnapshot(error=str(exc))
            self._publish(snapshot)
            try:
                await asyncio.wait_for(stop.wait(), self._interval_s)
            except asyncio.TimeoutError:
                pass

    def _publish(self, snapshot: MarketSnapshot) -> None:
        if snapshot.online != self._was_online:  # un seul log par changement d'état, pas toutes les 10 s
            if snapshot.online:
                logger.info("Flux de marché Yahoo Finance en ligne")
            else:
                logger.warning("Flux de marché Yahoo Finance indisponible : %s", snapshot.error or "inconnu")
            self._was_online = snapshot.online
        self._bus.publish(ev.MarketUpdated(
            symbol=DISPLAY_SYMBOL, online=snapshot.online, price=snapshot.price, week_high=snapshot.week_high,
            week_low=snapshot.week_low, source=SOURCE_LABEL,
        ))
