"""Tâches de maintenance exécutées dans le worker : ajustement de SL par message et fermeture d'urgence."""
from __future__ import annotations

from dataclasses import dataclass

from v2.brokers.base import BrokerSession
from v2.core import tracking
from v2.core.models import SlUpdate


@dataclass(frozen=True)
class SlUpdateJob:
    update: SlUpdate
    symbol: str = ""  # symbole broker ; vide = toutes les positions du bot


@dataclass(frozen=True)
class SlUpdateReport:
    login: int
    matched: int = 0  # positions du bot concernées
    updated: int = 0  # modifiées ou déjà à la bonne valeur
    failed: int = 0
    errors: tuple[str, ...] = ()


def run_sl_update(session: BrokerSession, job: SlUpdateJob) -> SlUpdateReport:
    account = session.account
    positions = session.open_positions(job.symbol or None)
    if positions is None:
        return SlUpdateReport(account.login, failed=1, errors=("Lecture des positions impossible",))

    digits: dict[str, int] = {}

    def digits_of(symbol: str) -> int:
        if symbol not in digits:
            spec = session.symbol_spec(symbol)
            digits[symbol] = spec.digits if spec else 5
        return digits[symbol]

    plan = tracking.plan_sl_update(positions, job.update.new_sl, account.magic_number, digits_of)
    errors: list[str] = []
    for position, target in plan.moves:
        result = session.modify_stop(position.ticket, target)
        if not result.ok:
            errors.append(f"ticket {position.ticket} : {result.message}")
    failed = len(errors)
    return SlUpdateReport(account.login, plan.matched, plan.matched - failed, failed, tuple(errors))


@dataclass(frozen=True)
class EmergencyJob:
    """Fermeture de toutes les positions et ordres en attente du bot sur le compte."""


@dataclass(frozen=True)
class EmergencyReport:
    login: int
    closed: int = 0
    cancelled: int = 0
    failed: int = 0
    errors: tuple[str, ...] = ()


def run_emergency(session: BrokerSession, job: EmergencyJob) -> EmergencyReport:
    account = session.account
    positions, orders = session.open_positions(None), session.pending_orders()
    if positions is None or orders is None:
        return EmergencyReport(account.login, failed=1, errors=("Lecture des positions/ordres impossible",))

    position_tickets, order_tickets = tracking.select_emergency_targets(positions, orders, account.magic_number)
    errors: list[str] = []
    cancelled = closed = 0
    for ticket in order_tickets:  # d'abord les ordres : un ordre déclenché entre-temps deviendrait une position
        result = session.cancel_order(ticket)
        cancelled += result.ok
        if not result.ok:
            errors.append(f"annulation de l'ordre {ticket} : {result.message}")
    for ticket in position_tickets:
        result = session.close_position(ticket)
        closed += result.ok
        if not result.ok:
            errors.append(f"fermeture de la position {ticket} : {result.message}")
    return EmergencyReport(account.login, closed, cancelled, len(errors), tuple(errors))
