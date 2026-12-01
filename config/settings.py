"""Configuration typée et validée, chargée une seule fois depuis `.env` : aucune variable globale mutable.

Les clés et unités du `.env` de la V1 sont conservées (RISK_MODE, FIXED_TRADE_RISK_PCT en FRACTION, SAFE_ZONE_PCT...).
Une valeur invalide est une erreur explicite (ConfigError) : plus de repli silencieux sur le défaut.
Pour changer un réglage à chaud : `settings.with_trading(...)` crée un NOUVEL objet, transmis au moteur.
"""
from __future__ import annotations

import dataclasses
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping, TypeVar

from dotenv import dotenv_values

from v2.core.models import RiskMode, TradingParams

# Une fois compilé, les données (.env, base, logs) vivent à côté de l'exécutable.
V2_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent
T = TypeVar("T")


class ConfigError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("Configuration invalide : " + " ; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class TelegramSettings:
    api_id: int | None = None
    api_hash: str = dataclasses.field(default="", repr=False)
    phone: str = ""
    channel: int | str = ""

    def missing(self) -> list[str]:
        """Réglages Telegram obligatoires pour écouter le canal."""
        needed = {"TELEGRAM_API_ID": self.api_id, "TELEGRAM_API_HASH": self.api_hash, "TELEGRAM_CHANNEL_ID": self.channel}
        return [name for name, value in needed.items() if value in (None, "")]


@dataclass(frozen=True)
class Settings:
    trading: TradingParams
    telegram: TelegramSettings
    mt5_timeout_ms: int = 30000
    base_terminal: str | None = None  # terminal MT5 à cloner pour les instances isolées
    ui_theme: str = "PICARD"
    symbol_overrides: Mapping[str, str] = MappingProxyType({})
    data_dir: Path = V2_DIR / "data"
    log_dir: Path = V2_DIR / "logs"
    env_file: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "signalbot_v2.db"

    def with_trading(self, **changes: object) -> "Settings":
        """Copie avec des paramètres de trading modifiés (validés)."""
        trading = dataclasses.replace(self.trading, **changes)
        problems = trading.validate()
        if problems:
            raise ConfigError(problems)
        return dataclasses.replace(self, trading=trading)

    @classmethod
    def load(cls, env: Mapping[str, str] | None = None, root: Path | None = None) -> "Settings":
        """`env` fourni : utilisé tel quel (tests). Sinon : `.env` de v2/ ou de la racine du dépôt, puis os.environ."""
        env_file: Path | None = None
        if env is None:
            env_file = find_env_file(root)
            values: dict[str, str] = {k: v for k, v in (dotenv_values(env_file) if env_file else {}).items() if v is not None}
            values.update(os.environ)  # l'environnement du processus prime sur le fichier
        else:
            values = dict(env)
        reader = _Reader(values)

        trading = TradingParams(
            risk_mode=reader.get("RISK_MODE", RiskMode.STANDARD, RiskMode.parse),
            # V1 : fraction (0.03) ; V2 : pourcentage (3.0)
            fixed_trade_risk_pct=reader.get("FIXED_TRADE_RISK_PCT", 0.03, float) * 100,
            deviation=reader.get("DEFAULT_DEVIATION", 20, int),
            safe_zone_ratio=reader.get("SAFE_ZONE_PCT", 0.75, float),
            safe_zone_retracement_points=reader.get("SAFE_ZONE_RETRACEMENT_POINTS", 20.0, float),
            sniper_zone_ratio=reader.get("SNIPER_ZONE_PCT", 0.8, float),
            sniper_wait_s=reader.get("SNIPER_WAIT_S", 15.0, float),
            layer_delay_2_s=reader.get("LAYER_DELAY_2_S", 120.0, float),
            layer_delay_3_s=reader.get("LAYER_DELAY_3_S", 240.0, float),
        )
        channel_raw = values.get("TELEGRAM_CHANNEL_ID", "").strip()
        telegram = TelegramSettings(
            api_id=reader.get("TELEGRAM_API_ID", None, int),
            api_hash=values.get("TELEGRAM_API_HASH", "").strip(),
            phone=values.get("TELEGRAM_PHONE", "").strip(),
            channel=int(channel_raw) if channel_raw.lstrip("-").isdigit() else channel_raw,
        )
        timeout = reader.get("MT5_TIMEOUT_MS", 30000, int)
        overrides = reader.get("SYMBOL_MAP_JSON", {}, _parse_symbol_map)
        theme = values.get("UI_THEME", "").strip().upper() or "PICARD"

        problems = reader.problems + trading.validate()
        if timeout < 1000:
            problems.append("MT5_TIMEOUT_MS doit être >= 1000")
        if problems:
            raise ConfigError(problems)
        return cls(
            trading=trading, telegram=telegram, mt5_timeout_ms=timeout,
            base_terminal=values.get("MT5_PATH", "").strip().strip('"') or None, ui_theme=theme,
            symbol_overrides=MappingProxyType(overrides), env_file=env_file,
        )


def find_env_file(root: Path | None = None) -> Path | None:
    """`.env` de v2/ en priorité, sinon celui de la racine du dépôt parent (seulement si le dossier s'appelle `v2`)."""
    fallback = root or (V2_DIR.parent if V2_DIR.name == "v2" else None)
    for directory in (V2_DIR, fallback):
        candidate = directory / ".env" if directory else None
        if candidate is not None and candidate.is_file():
            return candidate
    return None


def _parse_symbol_map(raw: str) -> dict[str, str]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("un objet JSON est attendu")
    return {str(k): str(v) for k, v in data.items()}


class _Reader:
    """Lit des variables typées en collectant TOUTES les erreurs (affichées d'un coup à l'utilisateur)."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = values
        self.problems: list[str] = []

    def get(self, name: str, default: T, parse: Callable[[str], T]) -> T:
        raw = self._values.get(name, "").strip()
        if not raw:
            return default
        try:
            return parse(raw)
        except (ValueError, TypeError) as exc:
            self.problems.append(f"{name}={raw!r} : {exc}")
            return default
