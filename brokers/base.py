"""Interface abstraite des courtiers : le moteur ne connaît que ces contrats (MT5 n'est qu'une implémentation)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, Collection, Sequence

from v2.core.models import (
    AccountConfig, AccountState, Candle, OrderRequest, OrderResult, PendingOrderInfo, PositionInfo, Side, SymbolSpec, Tick,
)


class BrokerSession(ABC):
    """Session ouverte sur UN compte. Toutes les méthodes sont bloquantes et ne lèvent pas d'exception métier :
    l'indisponibilité est signalée par None ou par un OrderResult(ok=False)."""

    account: AccountConfig

    @property
    def aborted(self) -> bool:
        """True quand la fermeture d'urgence demande d'interrompre les envois d'ordres en cours."""
        return False

    @abstractmethod
    def account_state(self, symbol: str | None = None) -> AccountState | None:
        """Equity, solde et date serveur du compte (`symbol` sert à lire l'heure serveur)."""

    @abstractmethod
    def symbol_spec(self, symbol: str) -> SymbolSpec | None:
        """Spécifications du symbole (le symbole est sélectionné dans le terminal si besoin)."""

    @abstractmethod
    def tick(self, symbol: str) -> Tick | None:
        """Dernier tick (bid/ask) au moment de l'appel."""

    @abstractmethod
    def loss_per_lot(self, side: Side, symbol: str, entry: float, stop: float) -> float | None:
        """Perte (montant positif, devise du compte) d'1 lot entre `entry` et `stop` ; None si incalculable."""

    @abstractmethod
    def send(self, request: OrderRequest) -> OrderResult:
        """Envoie un ordre (requotes gérées par l'implémentation)."""

    @abstractmethod
    def is_position_open(self, ticket: int) -> bool | None:
        """True/False selon la présence de la position ; None si le broker ne répond pas."""

    @abstractmethod
    def open_positions(self, symbol: str | None = None) -> list[PositionInfo] | None:
        """Positions ouvertes du compte (toutes, ou d'un symbole) ; None si le broker ne répond pas."""

    @abstractmethod
    def pending_orders(self) -> list[PendingOrderInfo] | None:
        """Ordres en attente du compte ; None si le broker ne répond pas."""

    def candles(self, symbol: str, count: int = 16) -> list[Candle] | None:
        """Dernières bougies M5 (instantané de marché du trade) ; None si non pris en charge ou indisponible."""
        return None

    def terminal_status(self) -> "TerminalStatus | None":
        """État du terminal et du compte connectés ; None si non pris en charge ou illisible."""
        return None

    @abstractmethod
    def close_position(self, ticket: int) -> OrderResult:
        """Ferme la position au marché ; ok=True aussi si elle est déjà absente."""

    @abstractmethod
    def cancel_order(self, ticket: int) -> OrderResult:
        """Annule un ordre en attente ; ok=True aussi s'il n'existe plus (déclenché ou déjà annulé)."""

    @abstractmethod
    def modify_stop(self, ticket: int, price: float) -> OrderResult:
        """Place le stop loss d'une position ; ok=True aussi s'il est déjà à cette valeur."""


@dataclass(frozen=True)
class TerminalStatus:
    """Instantané de lecture seule d'un terminal connecté (aucun ordre, aucun impact sur le compte)."""

    login: int
    server: str
    balance: float
    equity: float
    currency: str
    algo_trading: bool  # bouton « Algo Trading » du terminal : s'il est coupé, MT5 refuse tout ordre (retcode 10027)
    ping_ms: float | None = None


@dataclass(frozen=True)
class TerminalCheck:
    """Résultat de `Broker.warm_up_terminal`."""

    login: int
    ok: bool
    cold_start: bool = False  # True : premier démarrage à froid de l'instance (timeout allongé)
    status: TerminalStatus | None = None
    error: str = ""


def read_terminal_status(session: BrokerSession, _payload: Any = None) -> TerminalStatus | None:
    """Tâche de worker (fonction de module : picklable)."""
    return session.terminal_status()


@dataclass(frozen=True)
class JobResult:
    login: int
    value: Any = None
    error: str = ""  # panne du worker ou de la connexion : les ordres ont pu partir, ne jamais rejouer

    @property
    def ok(self) -> bool:
        return not self.error


# Une tâche est une fonction de MODULE (picklable) appelée dans le worker avec la session ouverte.
JobFunc = Callable[[BrokerSession, Any], Any]


class Broker(ABC):
    @abstractmethod
    def run(self, func: JobFunc, jobs: Sequence[tuple[AccountConfig, Any]], *, priority: bool = False) -> list[JobResult]:
        """Exécute `func(session, job)` pour chaque compte, en parallèle entre terminaux. Résultats dans l'ordre des jobs.

        `priority=True` : passe devant les tâches en attente de chaque worker (fermeture d'urgence).
        """

    @abstractmethod
    def hold_sessions(self, logins: Collection[int]) -> None:
        """Garde ouvertes les sessions de ces comptes (trade suivi) et ferme toutes les autres (silence au repos)."""

    @abstractmethod
    def shutdown(self) -> None:
        """Ferme sessions, workers et terminaux du bot."""

    def is_cold_start(self, account: AccountConfig) -> bool:
        """True si le terminal isolé du compte n'a encore jamais démarré (dossiers internes à générer)."""
        return False

    def warm_up_terminal(self, account: AccountConfig) -> TerminalCheck:
        """Démarre le terminal isolé du compte (crée ses dossiers internes) et vérifie la connexion, hors signal.

        Lecture seule : aucun ordre. Ne lève pas d'exception ; l'échec est décrit dans `TerminalCheck.error`.
        """
        cold = self.is_cold_start(account)
        result = self.run(read_terminal_status, [(account, None)])[0]
        if not result.ok:
            return TerminalCheck(account.login, False, cold, error=result.error)
        if result.value is None:
            return TerminalCheck(account.login, False, cold, error="terminal connecté mais état illisible")
        return TerminalCheck(account.login, True, cold, result.value)

    def request_abort(self) -> None:
        """Demande aux tâches en cours d'arrêter d'envoyer de nouveaux ordres (`BrokerSession.aborted`)."""

    def clear_abort(self) -> None:
        """Lève la demande d'interruption."""
