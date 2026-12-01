"""Snapshots de marché : les bougies M5 prises à l'exécution d'un trade, en JSON (50 derniers conservés)."""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from v2.core.models import Candle

logger = logging.getLogger(__name__)

MAX_SNAPSHOTS = 50
_SAFE = re.compile(r"[^A-Za-z0-9._-]")


@dataclass(frozen=True)
class SnapshotInfo:
    path: Path
    label: str  # texte affiché dans la liste de l'interface


class SnapshotStore:
    """`directory=None` désactive l'écriture (tests, base en mémoire)."""

    def __init__(self, directory: Path | str | None, max_files: int = MAX_SNAPSHOTS) -> None:
        self.directory = Path(directory) if directory else None
        self._max_files = max_files

    def save(self, *, signal_id: str, login: int, symbol: str, side: str, tickets: Sequence[int], entry_price: float,
             stop_loss: float, take_profits: Sequence[float], lots: float, candles: Sequence[Candle],
             ts: float | None = None) -> Path | None:
        """Écrit le snapshot et purge les plus anciens ; None si désactivé ou en cas d'erreur d'écriture."""
        if self.directory is None or not candles:
            return None
        stamp = datetime.fromtimestamp(ts or datetime.now(timezone.utc).timestamp(), tz=timezone.utc)
        name = f"trade_{stamp:%Y%m%d_%H%M%S}_{_SAFE.sub('_', symbol)}_{login}_{_SAFE.sub('_', signal_id)[-24:]}.json"
        payload: dict[str, Any] = {
            "signal_id": signal_id, "login": login, "symbol": symbol, "timeframe": "M5", "action": side,
            "tickets": list(tickets), "entry_price": entry_price, "stop_loss": stop_loss,
            "take_profits": list(take_profits), "lots": lots, "saved_at": stamp.isoformat(),
            "candles": [{"time": datetime.fromtimestamp(c.time, tz=timezone.utc).isoformat(), "open": c.open,
                         "high": c.high, "low": c.low, "close": c.close, "tick_volume": c.volume} for c in candles],
        }
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / name
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            logger.exception("Écriture du snapshot impossible")
            return None
        self._purge()
        return path

    def list(self) -> list[SnapshotInfo]:
        """Snapshots disponibles, le plus récent d'abord."""
        if self.directory is None or not self.directory.is_dir():
            return []
        files = sorted(self.directory.glob("trade_*.json"), key=lambda p: p.name, reverse=True)
        return [SnapshotInfo(p, self._label(p)) for p in files]

    @staticmethod
    def load(path: Path | str) -> dict[str, Any]:
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def _purge(self) -> None:
        assert self.directory is not None
        files = sorted(self.directory.glob("trade_*.json"), key=lambda p: p.name)
        for old in files[: max(0, len(files) - self._max_files)]:
            try:
                old.unlink()
            except OSError:
                logger.debug("Suppression du snapshot %s impossible", old, exc_info=True)

    @staticmethod
    def _label(path: Path) -> str:
        parts = path.stem.split("_")  # trade_YYYYMMDD_HHMMSS_SYMBOL_LOGIN_ID
        if len(parts) >= 5:
            d, t = parts[1], parts[2]
            return f"{d[:4]}-{d[4:6]}-{d[6:]} {t[:2]}:{t[2:4]}:{t[4:]}  {parts[3]}  #{parts[4]}"
        return path.stem
