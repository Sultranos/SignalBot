"""Configuration typée et validée, chargée une seule fois depuis `.env` : aucune variable globale mutable.

Les clés et unités du `.env` de la V1 sont conservées (RISK_MODE, FIXED_TRADE_RISK_PCT en FRACTION, SAFE_ZONE_PCT...).
Une valeur invalide est une erreur explicite (ConfigError) : plus de repli silencieux sur le défaut.
Pour changer un réglage à chaud : `settings.with_trading(...)` crée un NOUVEL objet, transmis au moteur.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping, TypeVar

from dotenv import dotenv_values

from v2.core.models import RiskMode, TradingParams
from v2.core.risk import parse_hours_range

# Une fois compilé, les données (.env, base, logs) vivent à côté de l'exécutable.
V2_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent
DEFAULT_MT5_PATH = r"C:\Program Files\MetaTrader 5\terminal64.exe"
DEFAULT_MAGIC_NUMBER = 123456
MAX_MAGIC_NUMBER = 2_147_483_647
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
class SignalFilters:
    """Filtres des messages Telegram, relus à chaque message : une modification s'applique sans redémarrage."""

    allowed_senders: tuple[str, ...] = ()  # vide = tous les expéditeurs du canal
    ignored_keywords: tuple[str, ...] = ()
    max_signal_age_s: int = 120


@dataclass(frozen=True)
class Settings:
    trading: TradingParams
    telegram: TelegramSettings
    mt5_timeout_ms: int = 30000
    base_terminal: str | None = DEFAULT_MT5_PATH  # terminal MT5 standard (et modèle des instances isolées)
    mt5_magic_number: int = DEFAULT_MAGIC_NUMBER
    filters: SignalFilters = SignalFilters()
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

        deviation = reader.get("MAX_DEVIATION_POINTS", None, int)  # DEFAULT_DEVIATION : ancien nom, toujours lu
        trading = TradingParams(
            risk_mode=reader.get("RISK_MODE", RiskMode.STANDARD, RiskMode.parse),
            # V1 : fraction (0.03) ; V2 : pourcentage (3.0)
            fixed_trade_risk_pct=reader.get("FIXED_TRADE_RISK_PCT", 0.03, float) * 100,
            deviation=deviation if deviation is not None else reader.get("DEFAULT_DEVIATION", 30, int),
            safe_zone_ratio=reader.get("SAFE_ZONE_PCT", 0.75, float),
            safe_zone_retracement_points=reader.get("SAFE_ZONE_RETRACEMENT_POINTS", 20.0, float),
            sniper_zone_ratio=reader.get("SNIPER_ZONE_PCT", 0.8, float),
            sniper_wait_s=reader.get("SNIPER_WAIT_S", 15.0, float),
            layer_delay_2_s=reader.get("LAYER_DELAY_2_S", 120.0, float),
            layer_delay_3_s=reader.get("LAYER_DELAY_3_S", 240.0, float),
            be_auto_enabled=reader.get("BE_AUTO_ENABLED", True, parse_bool),
            be_offset_pips=reader.get("BE_OFFSET_PIPS", 1.0, parse_float),
            max_spread_points=reader.get("MAX_SPREAD_POINTS", 0, int),
            trading_hours_enabled=reader.get("TRADING_HOURS_ENABLED", False, parse_bool),
            trading_hours_range=reader.get("TRADING_HOURS_RANGE", "08:00-21:00", normalize_hours),
        )
        filters = SignalFilters(
            allowed_senders=reader.get("ALLOWED_SENDERS", (), parse_list),
            ignored_keywords=reader.get("IGNORED_KEYWORDS", (), parse_list),
            max_signal_age_s=reader.get("MAX_SIGNAL_AGE_SEC", 120, bounded_int(10, 3600)),
        )
        magic = reader.get("MT5_MAGIC_NUMBER", DEFAULT_MAGIC_NUMBER, bounded_int(1, MAX_MAGIC_NUMBER))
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
            trading=trading, telegram=telegram, mt5_timeout_ms=timeout, filters=filters, mt5_magic_number=magic,
            base_terminal=(values.get("MT5_DEFAULT_PATH", "").strip().strip('"') or values.get("MT5_PATH", "").strip().strip('"')
                           or DEFAULT_MT5_PATH),  # MT5_PATH : ancien nom
            ui_theme=theme, symbol_overrides=MappingProxyType(overrides), env_file=env_file,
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


def parse_bool(raw: str) -> bool:
    key = raw.strip().lower()
    if key in {"1", "true", "yes", "on", "oui", "vrai"}:
        return True
    if key in {"0", "false", "no", "off", "non", "faux"}:
        return False
    raise ValueError("un booléen est attendu (true/false)")


def parse_float(raw: str) -> float:
    return float(raw.replace(",", "."))  # virgule décimale acceptée (saisie française)


def parse_list(raw: str) -> tuple[str, ...]:
    """Liste séparée par des virgules (ou points-virgules / retours à la ligne), sans doublon ni valeur vide."""
    items = (part.strip() for part in re.split(r"[,;\n]", raw))
    return tuple(dict.fromkeys(item for item in items if item))


def bounded_int(low: int, high: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        value = int(raw)
        if not low <= value <= high:
            raise ValueError(f"doit être compris entre {low} et {high}")
        return value
    return parse


def normalize_hours(raw: str) -> str:
    start, end = parse_hours_range(raw)
    return f"{start:%H:%M}-{end:%H:%M}"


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
