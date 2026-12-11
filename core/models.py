"""Modèles métier typés et immuables.

Aucune dépendance à MetaTrader5, Tkinter, SQLite ni à la configuration : ce module est 100 % pur.
Unités : les risques et drawdowns sont en POURCENT (3.0 = 3 %), les ratios de zone en fraction (0.75).
"""
from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def is_buy(self) -> bool:
        return self is Side.BUY


class RiskMode(str, Enum):
    """Les valeurs sont celles du .env de la V1 (RISK_MODE)."""

    STANDARD = "SPLIT"  # le risque du compte est divisé entre toutes les fractions
    ENGAGED = "FIXED_PER_TRADE"  # N % fixe par position (plafonné par le risque total du compte)

    @classmethod
    def parse(cls, raw: str) -> "RiskMode":
        key = raw.strip().upper().replace("É", "E").replace(" ", "_")
        aliases = {
            "SPLIT": cls.STANDARD, "STANDARD": cls.STANDARD,
            "FIXED_PER_TRADE": cls.ENGAGED, "ENGAGED": cls.ENGAGED, "ENGAGE": cls.ENGAGED,
        }
        if key not in aliases:
            raise ValueError(f"mode de risque inconnu : {raw!r} (SPLIT/STANDARD ou FIXED_PER_TRADE/ENGAGED)")
        return aliases[key]


class OrderKind(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP = "STOP"


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# --------------------------------------------------------------------------- signaux

@dataclass(frozen=True)
class Signal:
    signal_id: str
    side: Side
    symbol: str  # symbole canonique (ex: XAUUSD)
    entry_min: float
    entry_max: float
    stop_loss: float
    take_profits: tuple[float, ...]
    raw_symbol: str = ""
    broker_symbol: str = ""  # renseigné par le moteur (mapping broker)
    source: str = ""
    message_id: int | None = None

    @property
    def trade_symbol(self) -> str:
        return self.broker_symbol or self.symbol


@dataclass(frozen=True)
class SlUpdate:
    """Demande d'ajustement du stop loss des positions ouvertes (sans nouvel ordre)."""

    new_sl: float
    symbol: str = ""


# --------------------------------------------------------------------------- comptes

def _to_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} doit être un entier")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    raise ValueError(f"{name} doit être un entier (reçu {value!r})")


def _to_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} doit être un nombre")
    try:
        number = float(str(value).replace(",", ".")) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} doit être un nombre (reçu {value!r})") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} doit être un nombre fini")
    return number


@dataclass(frozen=True)
class AccountConfig:
    login: int
    name: str
    server: str
    live: bool  # compte réel : plafonds de risque stricts, jamais de profil demo
    profile: str
    max_daily_drawdown_pct: float
    max_risk_per_trade_pct: float
    magic_number: int = 123456
    enabled: bool = True
    terminal_path: str | None = None  # terminal MT5 à cloner en instance portable (jamais utilisé directement)
    password: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        if isinstance(self.login, bool) or not isinstance(self.login, int) or self.login <= 0:
            raise ValueError("login doit être un entier positif")
        for label, value in (("name", self.name), ("server", self.server), ("profile", self.profile)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{label} doit être un texte non vide")
        if not isinstance(self.live, bool):
            raise ValueError("live doit être explicitement vrai ou faux")
        if not (_finite(self.max_daily_drawdown_pct) and _finite(self.max_risk_per_trade_pct)):
            raise ValueError("les limites de risque doivent être des nombres finis")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "AccountConfig":
        """Construit un compte depuis des données brutes ; lève ValueError sur un type invalide."""
        try:
            return cls(
                login=_to_int(raw["login"], "login"),
                name=str(raw.get("name") or raw["login"]).strip(),
                server=str(raw["server"]).strip(),
                live=raw["live"],
                profile=str(raw["profile"]).strip(),
                max_daily_drawdown_pct=_to_float(raw["max_daily_drawdown_pct"], "max_daily_drawdown_pct"),
                max_risk_per_trade_pct=_to_float(raw["max_risk_per_trade_pct"], "max_risk_per_trade_pct"),
                magic_number=_to_int(raw.get("magic_number", 123456), "magic_number"),
                enabled=bool(raw.get("enabled", True)),
                terminal_path=(str(raw["terminal_path"]).strip() or None) if raw.get("terminal_path") else None,
                password=str(raw.get("password", "")),
            )
        except KeyError as exc:
            raise ValueError(f"champ obligatoire manquant : {exc.args[0]}") from None

    @property
    def badge(self) -> str:
        return "[LIVE]" if self.live else "[DEMO]"


# --------------------------------------------------------------------------- paramètres de trading

@dataclass(frozen=True)
class TradingParams:
    """Paramètres de trading transmis à CHAQUE lot (les workers ne lisent jamais de configuration)."""

    risk_mode: RiskMode = RiskMode.STANDARD
    fixed_trade_risk_pct: float = 3.0  # mode engagé : risque par position, en %
    deviation: int = 20
    safe_zone_ratio: float = 0.75  # fraction du trajet entrée -> TP1 qui active la zone sûre
    safe_zone_retracement_points: float = 20.0
    sniper_zone_ratio: float = 0.8
    sniper_wait_s: float = 15.0
    layer_delay_2_s: float = 120.0
    layer_delay_3_s: float = 240.0
    layering_min_range_points: float = 20.0
    max_deferred_retries: int = 3
    be_auto_enabled: bool = True  # TP1 fermé : le SL du TP2 passe au break-even
    be_offset_pips: float = 1.0  # coussin de sécurité au-delà du prix d'entrée (1 pip = 10 points)
    max_spread_points: int = 0  # 0 = désactivé ; sinon aucune ouverture au-dessus de ce spread
    trading_hours_enabled: bool = False
    trading_hours_range: str = "08:00-21:00"  # "HH:MM-HH:MM", heure locale de la machine

    def validate(self) -> list[str]:
        problems: list[str] = []
        if not 0 < self.fixed_trade_risk_pct < 100:
            problems.append("FIXED_TRADE_RISK doit être dans ]0, 100[ %")
        if self.deviation < 0:
            problems.append("DEFAULT_DEVIATION doit être >= 0")
        if not 0 < self.safe_zone_ratio < 1:
            problems.append("SAFE_ZONE_PCT doit être une fraction dans ]0, 1[")
        if self.safe_zone_retracement_points <= 0:
            problems.append("SAFE_ZONE_RETRACEMENT_POINTS doit être > 0")
        if not 0 < self.sniper_zone_ratio <= 1:
            problems.append("SNIPER_ZONE_PCT doit être une fraction dans ]0, 1]")
        for name in ("sniper_wait_s", "layer_delay_2_s", "layer_delay_3_s", "layering_min_range_points"):
            if not getattr(self, name) >= 0:  # rejette aussi NaN
                problems.append(f"{name} doit être >= 0")
        if self.max_deferred_retries < 1:
            problems.append("max_deferred_retries doit être >= 1")
        if not self.be_offset_pips >= 0:
            problems.append("BE_OFFSET_PIPS doit être >= 0")
        if self.max_spread_points < 0:
            problems.append("MAX_SPREAD_POINTS doit être >= 0")
        return problems


# --------------------------------------------------------------------------- données broker

@dataclass(frozen=True)
class SymbolSpec:
    volume_min: float
    volume_max: float
    volume_step: float
    point: float
    digits: int


@dataclass(frozen=True)
class Tick:
    bid: float
    ask: float
    time: float = 0.0


@dataclass(frozen=True)
class AccountState:
    equity: float
    balance: float = 0.0
    currency: str = ""
    server_date: str = ""  # date serveur ISO (AAAA-MM-JJ)


@dataclass(frozen=True)
class RiskState:
    """État journalier du risque d'un compte (persisté par le processus parent uniquement)."""

    login: int
    server_date: str
    start_of_day_equity: float
    daily_lockout: bool = False


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    reason: str = ""
    mode: RiskMode = RiskMode.STANDARD
    drawdown_pct: float = 0.0
    risk_amount: float = 0.0
    risk_pct_per_position: float = 0.0
    total_risk_pct: float = 0.0
    capped: bool = False  # risque par position réduit pour respecter le plafond du compte
    lots_total: float = 0.0
    lots_tp1: float = 0.0
    lots_tp2: float = 0.0
    layer_first: float = 0.0  # mode standard avec layering : lot de la 1re fraction (immédiate)
    layer_deferred: float = 0.0  # lot de chacune des 2 fractions différées
    position_lots: float = 0.0  # mode engagé : lot de chaque position

    @classmethod
    def reject(cls, reason: str, **fields: Any) -> "RiskDecision":
        return cls(approved=False, reason=reason, **fields)


# --------------------------------------------------------------------------- ordres

@dataclass(frozen=True)
class PlannedOrder:
    label: str
    lots: float
    take_profit: float
    kind: OrderKind
    price: float | None  # None : prix du marché rafraîchi à l'envoi


@dataclass(frozen=True)
class DeferredSpec:
    label: str
    lots: float
    delay_s: float
    take_profit: float
    role: str  # "TP1" ou "TP2" : le ticket d'une fraction TP2 devient ticket_tp2 du trade


@dataclass(frozen=True)
class OrderPlan:
    orders: tuple[PlannedOrder, ...]
    deferred: tuple[DeferredSpec, ...] = ()
    sniper: bool = False
    tp1_label: str = "TP1"
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class OrderRequest:
    symbol: str
    side: Side
    kind: OrderKind
    lots: float
    price: float
    stop_loss: float
    take_profit: float
    deviation: int
    magic: int
    comment: str = "TG-signal"


@dataclass(frozen=True)
class OrderResult:
    ok: bool
    ticket: int = 0
    price: float = 0.0
    retcode: int = 0
    message: str = ""
    margin_error: bool = False  # retcode 10019 (No money)


@dataclass(frozen=True)
class PositionInfo:
    ticket: int
    symbol: str
    side: Side
    lots: float
    stop_loss: float
    take_profit: float
    magic: int


@dataclass(frozen=True)
class PendingOrderInfo:
    ticket: int
    symbol: str
    magic: int


@dataclass(frozen=True)
class Candle:
    time: int  # epoch (s)
    open: float
    high: float
    low: float
    close: float
    volume: int = 0


# --------------------------------------------------------------------------- suivi

@dataclass(frozen=True)
class DeferredFraction:
    label: str
    lots: float
    due: float  # epoch (s)
    take_profit: float
    role: str = "TP1"
    retries: int = 0


@dataclass(frozen=True)
class TrackedTrade:
    account_login: int
    symbol: str
    side: Side
    ticket_tp1: int
    ticket_tp2: int
    entry_price: float
    tp1_price: float
    first_price: float
    stop_loss: float
    signal_id: str = ""
    pending_tickets: tuple[int, ...] = ()  # ordres en attente et fractions différées ouvertes
    safe_zone_trigger: float = 0.0
    safe_zone_active: bool = False
    peak_price: float = 0.0
    deferred: tuple[DeferredFraction, ...] = ()
    trade_id: int | None = None

    def replace(self, **changes: Any) -> "TrackedTrade":
        return dataclasses.replace(self, **changes)
