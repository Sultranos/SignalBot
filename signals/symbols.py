"""Source unique du mapping des symboles (remplace SYMBOL_MAP de signal_parser.py ET de config.py de la V1).

Deux étapes : alias du message -> symbole canonique (parser), puis canonique -> symbole du broker (moteur).
"""
from __future__ import annotations

import re
from types import MappingProxyType
from typing import Mapping

ALIASES: Mapping[str, str] = MappingProxyType({
    "GOLD": "XAUUSD", "XAUUSD": "XAUUSD", "XAU": "XAUUSD",
    "SILVER": "XAGUSD", "XAGUSD": "XAGUSD",
    "OIL": "USOIL", "USOIL": "USOIL", "WTI": "USOIL",
    "BTC": "BTCUSD", "BITCOIN": "BTCUSD", "BTCUSD": "BTCUSD",
    "ETH": "ETHUSD", "ETHUSD": "ETHUSD",
    "NASDAQ": "NAS100", "NAS100": "NAS100",
    "US30": "US30", "DOW": "US30",
    "GER40": "GER40",
})

# Noms exacts des symboles chez le broker lorsqu'ils diffèrent du symbole canonique (valeurs de la V1).
BROKER_DEFAULTS: Mapping[str, str] = MappingProxyType({"US30": "US30.a", "GER40": "DE40.cash"})

_SEPARATORS_RE = re.compile(r"[^A-Z0-9.]")


def normalize(raw: str) -> str:
    """Majuscules, sans espaces ni caractères spéciaux (le point est conservé pour les suffixes)."""
    return _SEPARATORS_RE.sub("", (raw or "").upper())


def canonical_symbol(raw: str) -> str:
    """Symbole canonique d'un alias de message ; chaîne vide s'il est inconnu."""
    return ALIASES.get(normalize(raw), "")


def resolve_broker_symbol(raw_or_canonical: str, overrides: Mapping[str, str] | None = None) -> str:
    """Nom du symbole chez le broker. Priorité : surcharge sur l'alias saisi, surcharge sur le canonique,
    valeur par défaut du broker, symbole canonique."""
    normalized_overrides = {normalize(k): v for k, v in (overrides or {}).items() if normalize(k)}
    key = normalize(raw_or_canonical)
    canonical = ALIASES.get(key, key)
    for candidate in (key, canonical):
        if candidate in normalized_overrides:
            return normalized_overrides[candidate]
    return BROKER_DEFAULTS.get(canonical, canonical)
