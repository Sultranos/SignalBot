"""Fabriques et faux courtier pour les tests (aucun appel à MetaTrader5)."""
from __future__ import annotations

import dataclasses
from typing import Any, Collection, Sequence

from v2.brokers.base import Broker, BrokerSession, JobFunc, JobResult, TerminalStatus
from v2.core.models import (
    AccountConfig, AccountState, OrderKind, OrderRequest, OrderResult, PendingOrderInfo, PositionInfo, Side, Signal,
    SymbolSpec, Tick, TrackedTrade,
)

SPEC = SymbolSpec(volume_min=0.01, volume_max=100.0, volume_step=0.01, point=0.01, digits=2)


def make_account(login: int = 1, *, live: bool = True, name: str | None = None, server: str | None = None,
                 profile: str | None = None, dd: float | None = None, risk: float | None = None,
                 enabled: bool = True, password: str = "pw") -> AccountConfig:
    return AccountConfig(
        login=login, name=name or f"acc{login}", server=server or ("FTMO-Server3" if live else "MetaQuotes-Demo"),
        live=live, profile=profile or ("ftmo_challenge" if live else "demo"),
        max_daily_drawdown_pct=dd if dd is not None else (4.5 if live else 9.99),
        max_risk_per_trade_pct=risk if risk is not None else (3.0 if live else 4.99),
        enabled=enabled, password=password,
    )


def make_signal(side: Side = Side.BUY, entry: tuple[float, float] = (2000.0, 2000.0), sl: float = 1990.0,
                tps: tuple[float, ...] = (2010.0, 2020.0), signal_id: str = "s1", message_id: int | None = 1,
                symbol: str = "XAUUSD") -> Signal:
    if side is Side.SELL and sl == 1990.0:
        sl = 2010.0
    if side is Side.SELL and tps == (2010.0, 2020.0):
        tps = (1990.0, 1980.0)
    return Signal(signal_id=signal_id, side=side, symbol=symbol, entry_min=entry[0], entry_max=entry[1],
                  stop_loss=sl, take_profits=tps, raw_symbol=symbol, source="test", message_id=message_id)


def make_trade(**over: Any) -> TrackedTrade:
    base: dict[str, Any] = dict(
        account_login=1, symbol="XAUUSD", side=Side.BUY, ticket_tp1=1, ticket_tp2=2, entry_price=2000.0,
        tp1_price=2010.0, first_price=2000.0, stop_loss=1990.0, signal_id="s1", safe_zone_trigger=2007.5,
    )
    base.update(over)
    return TrackedTrade(**base)


class FakeSession(BrokerSession):
    def __init__(self, account: AccountConfig, *, equity: float = 10000.0, server_date: str = "2026-11-16",
                 bid: float = 2000.0, ask: float = 2000.0, spec: SymbolSpec = SPEC) -> None:
        self.account = account
        self.equity, self.server_date, self.bid, self.ask, self.spec = equity, server_date, bid, ask, spec
        self.sent: list[OrderRequest] = []
        self.positions: set[int] = set()
        self.closed: list[int] = []
        self.cancelled: list[int] = []
        self.stops: list[tuple[int, float]] = []
        self.margin_on_send: set[int] = set()  # rangs d'envoi (1 = premier) refusés avec 10019
        self.next_ticket = account.login * 1000 + 1
        self.infos: dict[int, PositionInfo] = {}
        self.orders: dict[int, PendingOrderInfo] = {}
        self.abort = False
        self.fail_close: set[int] = set()
        self.on_send = None  # rappel optionnel après chaque envoi (tests de concurrence)
        self.status = TerminalStatus(account.login, account.server, equity, equity, "USD", True)

    def terminal_status(self) -> TerminalStatus | None:
        return self.status

    @property
    def aborted(self) -> bool:
        return self.abort

    def account_state(self, symbol: str | None = None) -> AccountState | None:
        return AccountState(self.equity, self.equity, "USD", self.server_date)

    def symbol_spec(self, symbol: str) -> SymbolSpec | None:
        return self.spec

    def tick(self, symbol: str) -> Tick | None:
        return Tick(self.bid, self.ask)

    def loss_per_lot(self, side: Side, symbol: str, entry: float, stop: float) -> float | None:
        return abs(entry - stop) * 100  # contrat de 100 : 1 lot gagne/perd 100 par unité de prix

    def send(self, request: OrderRequest) -> OrderResult:
        self.sent.append(request)
        if self.on_send:
            self.on_send(self, request)
        if len(self.sent) in self.margin_on_send:
            return OrderResult(False, retcode=10019, message="No money", margin_error=True)
        ticket, self.next_ticket = self.next_ticket, self.next_ticket + 1
        if request.kind is OrderKind.MARKET:
            self.positions.add(ticket)
            self.infos[ticket] = PositionInfo(ticket, request.symbol, request.side, request.lots,
                                              request.stop_loss, request.take_profit, request.magic)
        else:
            self.orders[ticket] = PendingOrderInfo(ticket, request.symbol, request.magic)
        return OrderResult(True, ticket, request.price, 10009)

    def is_position_open(self, ticket: int) -> bool | None:
        return ticket in self.positions

    def open_positions(self, symbol: str | None = None) -> list[PositionInfo] | None:
        return [i for t, i in self.infos.items() if t in self.positions and (symbol is None or i.symbol == symbol)]

    def pending_orders(self) -> list[PendingOrderInfo] | None:
        return list(self.orders.values())

    def close_position(self, ticket: int) -> OrderResult:
        if ticket in self.fail_close:
            return OrderResult(False, ticket, message="market closed")
        self.closed.append(ticket)
        self.positions.discard(ticket)
        return OrderResult(True, ticket)

    def cancel_order(self, ticket: int) -> OrderResult:
        self.cancelled.append(ticket)
        self.orders.pop(ticket, None)
        return OrderResult(True, ticket)

    def modify_stop(self, ticket: int, price: float) -> OrderResult:
        self.stops.append((ticket, price))
        if ticket in self.infos:
            self.infos[ticket] = dataclasses.replace(self.infos[ticket], stop_loss=price)
        return OrderResult(True, ticket)


class FakeBroker(Broker):
    def __init__(self, sessions: Sequence[FakeSession]) -> None:
        self.sessions = {s.account.login: s for s in sessions}
        self.fail_logins: set[int] = set()
        self.run_calls = 0
        self.priorities: list[bool] = []
        self.holds: list[frozenset[int]] = []
        self.abort_calls: list[str] = []
        self.shut_down = False

    def run(self, func: JobFunc, jobs: Sequence[tuple[AccountConfig, Any]], *, priority: bool = False) -> list[JobResult]:
        self.run_calls += 1
        self.priorities.append(priority)
        results = []
        for account, job in jobs:
            if account.login in self.fail_logins:
                results.append(JobResult(account.login, error="worker en échec"))
            else:
                results.append(JobResult(account.login, func(self.sessions[account.login], job)))
        return results

    def hold_sessions(self, logins: Collection[int]) -> None:
        self.holds.append(frozenset(logins))

    def request_abort(self) -> None:
        self.abort_calls.append("abort")
        for session in self.sessions.values():
            session.abort = True

    def clear_abort(self) -> None:
        self.abort_calls.append("clear")
        for session in self.sessions.values():
            session.abort = False

    def shutdown(self) -> None:
        self.shut_down = True
