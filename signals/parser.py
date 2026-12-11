"""Parser de signaux Telegram (bibliothèque standard uniquement) : logique de la V1, sortie typée."""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Iterable

from v2.core.models import Side, Signal, SlUpdate
from v2.signals.symbols import ALIASES, canonical_symbol

_NUM = r"\d+(?:[.,]\d+)?"
_BUY_WORDS = r"(?:BUY|LONG)"
_SELL_WORDS = r"(?:SELL|SHORT)"
_ACTION_WORDS = rf"(?:{_BUY_WORDS}|{_SELL_WORDS})"

# Action + symbole : "BUY GOLD", "GOLD SHORT", "SELL XAUUSD"
_ACTION_RE = re.compile(
    rf"\b({_ACTION_WORDS})\b(?:\s+(?:LIMIT|STOP))?\s+([A-Z][A-Z0-9/._-]*)|([A-Z][A-Z0-9/._-]*)\s+\b({_ACTION_WORDS})\b",
    re.I,
)
# Entrée : range (4147-4157, "to"), ou prix précédé de @ / ZONE / ENTRY / PRICE
_ENTRY_RE = re.compile(
    rf"(?:@|ZONE|ENTRY|PRICE)?\s*[:=]?\s*({_NUM})\s*(?:[-–—~]|\bTO\b)\s*({_NUM})|(?:@|ZONE|ENTRY|PRICE)\s*[:=]?\s*({_NUM})",
    re.I,
)
_BARE_ENTRY_RE = re.compile(rf"[\s:@]*({_NUM})\b")
_SL_RE = re.compile(rf"\b(?:SL|STOP\s*LOSS|STOP)\b\s*[:=]?\s*({_NUM})", re.I)
# Take profit : l'index (T1, Target 2:) tient sur 1-2 chiffres ET doit être suivi de ':'/'=' ou d'un prix.
# Sans cette garde (V1), "TP 4140" était lu comme index 414 + prix 0 : TP nul, donc aucun TP côté MT5.
_TP_RE = re.compile(rf"\b(?:TP|TARGET|T)\s*(?:(\d{{1,2}})(?=\s*[:=]|\s+\d))?\s*[:=]?\s*({_NUM})", re.I)
_ORDER_WORD_RE = re.compile(rf"\b{_ACTION_WORDS}\b", re.I)
_SL_UPDATE_RE = re.compile(
    rf"\b(?:(?:MOVE|SET|UPDATE|MODIFY|ADJUST)\s+(?:THE\s+)?(?:SL|STOP\s*LOSS)(?:\s+TO)?|SL|STOP\s*LOSS)\b\s*[:=]?\s*(?:TO\s+)?({_NUM})",
    re.I,
)
_WORD_RE = re.compile(r"[A-Z][A-Z0-9]*", re.I)


def find_ignored_keyword(text: str, keywords: Iterable[str]) -> str | None:
    """Premier mot-clé (insensible à la casse) contenu dans le message, ou None ; sert à rejeter RECAP, PROMO, BILAN..."""
    haystack = text.casefold()
    for keyword in keywords:
        if keyword.strip() and keyword.strip().casefold() in haystack:
            return keyword.strip()
    return None


@dataclass(frozen=True)
class ParseResult:
    signal: Signal | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.signal is not None


def _to_float(value: str) -> float:
    return float(value.replace(",", "."))


def clean_message(text: str) -> str:
    """Normalise espaces et ponctuation."""
    text = text.replace("\u00a0", " ")
    text = re.sub(r"([:=])\s*[:=]+", r"\1", text)
    text = re.sub(r"[ \t]+", " ", text)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def parse_sl_update(text: str) -> SlUpdate | None:
    """Détecte 'move SL to XXX' / 'SL : XXX' dans un message sans BUY/SELL/SHORT/LONG ni TP."""
    cleaned = clean_message(text or "")
    if not cleaned or _ORDER_WORD_RE.search(cleaned) or _TP_RE.search(cleaned):
        return None
    match = _SL_UPDATE_RE.search(cleaned)
    if not match:
        return None
    new_sl = _to_float(match.group(1))
    if new_sl <= 0:
        return None
    raw = next((w.upper() for w in _WORD_RE.findall(cleaned) if w.upper() in ALIASES), "")
    return SlUpdate(new_sl=new_sl, symbol=ALIASES.get(raw, ""))


def parse_signal(
    message: str, *, signal_id: str = "", source: str = "", message_id: int | None = None
) -> ParseResult:
    """Analyse un message brut ; ParseResult.signal est renseigné seulement si le signal est complet et cohérent."""
    text = clean_message(message or "")

    m_act = _ACTION_RE.search(text)
    if not m_act:
        return ParseResult(error="Action (BUY/SELL/SHORT/LONG) ou symbole introuvable")
    raw_action = (m_act.group(1) or m_act.group(4)).upper()
    raw_symbol = (m_act.group(2) or m_act.group(3)).upper()
    side = Side.SELL if raw_action in ("SELL", "SHORT") else Side.BUY

    symbol = canonical_symbol(raw_symbol)
    if not symbol:
        return ParseResult(error=f"Symbole inconnu: {raw_symbol}")

    m_ent = _ENTRY_RE.search(text)
    if m_ent:
        entry_groups = [g for g in m_ent.groups() if g]
    else:
        m_bare = _BARE_ENTRY_RE.match(text[m_act.end():])  # prix seul après l'action (ex: "SELL GOLD 4150")
        if not m_bare:
            return ParseResult(error="Prix d'entrée (Zone/@) introuvable")
        entry_groups = [m_bare.group(1)]
    prices = [_to_float(g) for g in entry_groups]
    entry_min, entry_max = min(prices), max(prices)

    m_sl = _SL_RE.search(text)
    if not m_sl:
        return ParseResult(error="Stop Loss introuvable")
    stop_loss = _to_float(m_sl.group(1))

    tps = [(int(i) if i else 0, _to_float(v)) for i, v in _TP_RE.findall(text)]
    if not tps:
        return ParseResult(error="Aucun Take Profit trouvé")
    tps.sort(key=lambda t: t[0])
    take_profits = tuple(v for _, v in tps)

    if side is Side.BUY:
        if stop_loss >= entry_min:
            return ParseResult(error=f"BUY: SL ({stop_loss}) doit être < entry_min ({entry_min})")
        bad = [t for t in take_profits if t <= entry_max]
        if bad:
            return ParseResult(error=f"BUY: TP {bad} doivent être > entry_max ({entry_max})")
    else:
        if stop_loss <= entry_max:
            return ParseResult(error=f"SELL: SL ({stop_loss}) doit être > entry_max ({entry_max})")
        bad = [t for t in take_profits if t >= entry_min]
        if bad:
            return ParseResult(error=f"SELL: TP {bad} doivent être < entry_min ({entry_min})")

    return ParseResult(Signal(
        signal_id=signal_id or uuid.uuid4().hex, side=side, symbol=symbol, entry_min=entry_min,
        entry_max=entry_max, stop_loss=stop_loss, take_profits=take_profits, raw_symbol=raw_symbol,
        source=source, message_id=message_id,
    ))
