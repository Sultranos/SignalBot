"""Profils de risque par type de compte et validation bloquante des comptes.

Plafonds par défaut sur compte live : 4.5 % de drawdown journalier et 3 % de risque par trade
(marge de sécurité sous les limites du prop firm). Un compte dont les limites dépassent le plafond de son
profil est refusé : il n'est jamais chargé silencieusement.
"""
from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from v2.core.models import AccountConfig

FTMO_SERVER_RE = re.compile(r"^FTMO-(Server\d*|Demo\d*)$", re.IGNORECASE)


@dataclass(frozen=True)
class RiskProfile:
    name: str
    label: str
    live_allowed: bool
    max_daily_drawdown_pct: float  # plafond
    max_risk_per_trade_pct: float  # plafond (risque TOTAL d'un signal sur le compte)
    server_pattern: re.Pattern[str] | None = None


PROFILES: Mapping[str, RiskProfile] = MappingProxyType({
    "ftmo_challenge": RiskProfile("ftmo_challenge", "FTMO Challenge", True, 4.5, 3.0, FTMO_SERVER_RE),
    "ftmo_funded": RiskProfile("ftmo_funded", "FTMO Funded", True, 4.5, 3.0, FTMO_SERVER_RE),
    # Compte réel personnel (tout courtier hors FTMO) : mêmes plafonds stricts, aucun nom de serveur imposé.
    "personal_live": RiskProfile("personal_live", "Réel personnel", True, 4.5, 3.0),
    "demo": RiskProfile("demo", "Démo", False, 9.99, 4.99),
})

DEFAULT_LIVE_PROFILE = "ftmo_challenge"
DEFAULT_PERSONAL_PROFILE = "personal_live"
DEFAULT_DEMO_PROFILE = "demo"


class AccountValidationError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__(" ; ".join(problems))
        self.problems = problems


def get_profile(name: str) -> RiskProfile:
    try:
        return PROFILES[name]
    except KeyError:
        raise AccountValidationError([f"profil inconnu : {name!r} (disponibles : {', '.join(PROFILES)})"]) from None


def infer_live(server: str) -> bool:
    """Un serveur dont le nom ne contient pas 'demo' est considéré réel (choix prudent : plafonds stricts)."""
    return "demo" not in server.lower()


def default_profile(live: bool, server: str = "") -> str:
    """Profil par défaut : démo, FTMO pour un serveur FTMO, sinon réel personnel."""
    if not live:
        return DEFAULT_DEMO_PROFILE
    return DEFAULT_LIVE_PROFILE if FTMO_SERVER_RE.match(server.strip()) else DEFAULT_PERSONAL_PROFILE


def validate_account(account: AccountConfig) -> list[str]:
    """Liste des problèmes de configuration (vide si le compte est valide)."""
    problems: list[str] = []
    try:
        profile = get_profile(account.profile)
    except AccountValidationError as exc:
        return exc.problems

    if account.live and not profile.live_allowed:
        problems.append(f"un compte live ne peut pas utiliser le profil '{profile.name}'")
    if account.live and "demo" in account.server.lower():
        problems.append(f"compte marqué live mais serveur de démonstration '{account.server}'")
    if account.server != account.server.strip():
        problems.append("le serveur contient des espaces en début ou fin")
    if profile.server_pattern and not profile.server_pattern.match(account.server):
        problems.append(f"serveur '{account.server}' inattendu pour le profil {profile.label} (ex : FTMO-Server, FTMO-Server2, FTMO-Demo)")
    if not 0 < account.max_daily_drawdown_pct <= profile.max_daily_drawdown_pct:
        problems.append(
            f"drawdown journalier {account.max_daily_drawdown_pct}% hors ]0, {profile.max_daily_drawdown_pct}%] (profil {profile.label})"
        )
    if not 0 < account.max_risk_per_trade_pct <= profile.max_risk_per_trade_pct:
        problems.append(
            f"risque par trade {account.max_risk_per_trade_pct}% hors ]0, {profile.max_risk_per_trade_pct}%] (profil {profile.label})"
        )
    if account.magic_number <= 0:
        problems.append("magic_number doit être positif")
    return problems


def clamp_to_profile(account: AccountConfig) -> tuple[AccountConfig, list[str]]:
    """Ramène les limites au plafond du profil (jamais de hausse) ; retourne le compte et les ajustements faits."""
    profile = get_profile(account.profile)
    changes: list[str] = []
    drawdown, risk = account.max_daily_drawdown_pct, account.max_risk_per_trade_pct
    if drawdown > profile.max_daily_drawdown_pct:
        changes.append(f"drawdown journalier {drawdown}% ramené à {profile.max_daily_drawdown_pct}%")
        drawdown = profile.max_daily_drawdown_pct
    if risk > profile.max_risk_per_trade_pct:
        changes.append(f"risque par trade {risk}% ramené à {profile.max_risk_per_trade_pct}%")
        risk = profile.max_risk_per_trade_pct
    if not changes:
        return account, changes
    return dataclasses.replace(account, max_daily_drawdown_pct=drawdown, max_risk_per_trade_pct=risk), changes
