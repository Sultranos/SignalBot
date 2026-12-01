"""Faux module MetaTrader5 pour les tests (importable par nom dans un processus `spawn` : `v2.tests.fake_mt5`)."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import numpy as np  # MT5 renvoie des tableaux structurés ; le code testé n'en lit que rates[0]["time"]


class FakeMt5:
    TRADE_ACTION_DEAL, TRADE_ACTION_PENDING, TRADE_ACTION_SLTP, TRADE_ACTION_REMOVE = 1, 5, 6, 8
    ORDER_TYPE_BUY, ORDER_TYPE_SELL, ORDER_TYPE_BUY_LIMIT, ORDER_TYPE_SELL_LIMIT = 0, 1, 2, 3
    ORDER_TYPE_BUY_STOP, ORDER_TYPE_SELL_STOP = 4, 5
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    POSITION_TYPE_BUY, POSITION_TYPE_SELL = 0, 1
    TIMEFRAME_M1, TIMEFRAME_M5 = 1, 5

    def __init__(self, *, login: int = 0, equity: float = 10000.0, server_time: int = 1794700000) -> None:
        self.expected_login = login  # 0 : accepte n'importe quel login demandé
        self.equity = equity
        self.server_time = server_time
        self.initialized = False
        self.connected = True
        self.trade_allowed = True  # bouton « Algo Trading » du terminal
        self.logged_login = 0
        self.init_calls: list[dict[str, Any]] = []
        self.init_script: list[Any] = []  # True ou (code, message) consommés par appel à initialize
        self.shutdown_calls = 0
        self._error = (1, "Success")
        self.symbols = {
            "XAUUSD": SimpleNamespace(volume_min=0.01, volume_max=100.0, volume_step=0.01, point=0.01, digits=2, filling_mode=1),
            "EURUSD": SimpleNamespace(volume_min=0.01, volume_max=100.0, volume_step=0.01, point=0.00001, digits=5, filling_mode=2),
        }
        self.quotes = {"XAUUSD": (2000.0, 2000.2), "EURUSD": (1.1, 1.10002)}
        self.frozen_symbols: set[str] = set()  # symboles sans tick (marché fermé)
        self.positions: dict[int, SimpleNamespace] = {}
        self.orders: dict[int, SimpleNamespace] = {}
        self.sent: list[dict[str, Any]] = []
        self.retcode_script: list[int] = []  # retcodes forcés pour les prochains order_send
        self.next_ticket = 5000
        self.positions_error = False

    # ---- connexion
    def initialize(self, **kwargs: Any) -> bool:
        self.init_calls.append(kwargs)
        outcome = self.init_script.pop(0) if self.init_script else True
        if outcome is True:
            self.initialized = True
            self.logged_login = self.expected_login or kwargs.get("login", 0)
            return True
        self._error = outcome
        return False

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.initialized = False

    def last_error(self) -> tuple[int, str]:
        return self._error

    def terminal_info(self):
        return SimpleNamespace(connected=self.connected, ping_last=1500, trade_allowed=self.trade_allowed) if self.initialized else None

    def account_info(self):
        if not self.initialized:
            return None
        return SimpleNamespace(login=self.logged_login, equity=self.equity, balance=self.equity, currency="USD")

    # ---- marché
    def symbol_select(self, symbol: str, enable: bool = True) -> bool:
        return symbol in self.symbols

    def symbol_info(self, symbol: str):
        return self.symbols.get(symbol)

    def symbol_info_tick(self, symbol: str):
        if symbol not in self.quotes:
            return None
        bid, ask = self.quotes[symbol]
        return SimpleNamespace(bid=bid, ask=ask, time=0 if symbol in self.frozen_symbols else self.server_time)

    def copy_rates_from_pos(self, symbol: str, timeframe: int, start: int, count: int):
        if symbol not in self.symbols:
            return None
        dtype = [("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("tick_volume", "i8")]
        bid = self.quotes.get(symbol, (1.0, 1.0))[0]
        step = 60 if timeframe == self.TIMEFRAME_M1 else 300
        return np.array([(self.server_time - step * (count - i), bid - 1, bid + 1, bid - 2, bid + 0.5, 10 + i)
                         for i in range(count)], dtype=dtype)

    def order_calc_profit(self, order_type: int, symbol: str, volume: float, price_open: float, price_close: float):
        sign = 1 if order_type == self.ORDER_TYPE_BUY else -1
        return (price_close - price_open) * 100 * volume * sign

    # ---- ordres
    def order_send(self, request: dict[str, Any]):
        self.sent.append(dict(request))  # copie : le code testé modifie le prix entre deux essais
        if self.retcode_script:
            code = self.retcode_script.pop(0)
            return SimpleNamespace(retcode=code, comment="scripted", order=0, price=0.0, volume=0.0)
        action = request["action"]
        if action == self.TRADE_ACTION_DEAL and "position" in request:
            self.positions.pop(request["position"], None)
            return SimpleNamespace(retcode=10009, comment="done", order=request["position"], price=request["price"], volume=request["volume"])
        if action in (self.TRADE_ACTION_DEAL, self.TRADE_ACTION_PENDING):
            ticket, self.next_ticket = self.next_ticket, self.next_ticket + 1
            target = self.positions if action == self.TRADE_ACTION_DEAL else self.orders
            target[ticket] = SimpleNamespace(
                ticket=ticket, symbol=request["symbol"], type=request["type"] % 2, volume=request["volume"],
                sl=request["sl"], tp=request["tp"], magic=request["magic"])
            return SimpleNamespace(retcode=10009, comment="done", order=ticket, price=request["price"], volume=request["volume"])
        if action == self.TRADE_ACTION_SLTP:
            position = self.positions[request["position"]]
            if position.sl == request["sl"]:
                return SimpleNamespace(retcode=10025, comment="no changes", order=0, price=0.0, volume=0.0)
            position.sl = request["sl"]
            return SimpleNamespace(retcode=10009, comment="done", order=0, price=0.0, volume=0.0)
        if action == self.TRADE_ACTION_REMOVE:
            self.orders.pop(request["order"], None)
            return SimpleNamespace(retcode=10009, comment="removed", order=request["order"], price=0.0, volume=0.0)
        return None

    def positions_get(self, ticket: int | None = None, symbol: str | None = None):
        if self.positions_error:
            return None
        found = [p for p in self.positions.values()
                 if (ticket is None or p.ticket == ticket) and (symbol is None or p.symbol == symbol)]
        return tuple(found)

    def orders_get(self, ticket: int | None = None):
        return tuple(o for o in self.orders.values() if ticket is None or o.ticket == ticket)


_default = FakeMt5()


def __getattr__(name: str) -> Any:  # le module se comporte comme `MetaTrader5` dans un processus enfant
    return getattr(_default, name)
