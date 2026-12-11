"""Fenêtre principale : Header Data Cascade, barre latérale à sous-menus compacts, pages et footer 47-OMEGA CLOSE ALL.

Abonnée uniquement au bus d'événements : aucun import de MetaTrader5, du moteur ni des workers.
"""
from __future__ import annotations

import logging
import queue
import time
from dataclasses import dataclass
from tkinter import messagebox
from typing import Any, Callable

import customtkinter as ctk

from v2 import __version__
from v2.config.settings import Settings
from v2.core import events as ev
from v2.core.events import EventBus
from v2.core.updater import UpdateInfo, check_for_update, download_and_install_update
from v2.storage import SqliteStorage
from v2.ui.background import run_in_background
from v2.ui.context import AppPaths, PageContext
from v2.ui.controllers import AppController, PromptBroker, PromptRequest, UiEventPump
from v2.ui.pages.dashboard import DashboardPage
from v2.ui.pages.history import SECTIONS as HISTORY_SECTIONS, HistoryPage
from v2.ui.pages.logs import LogsPage
from v2.ui.pages.settings import SECTIONS as SETTINGS_SECTIONS, SettingsPage
from v2.ui.state import AlertTracker, CascadeInputs, CascadeModel, LogBuffer
from v2.ui.sysstats import SystemStats
from v2.ui.theme import Theme, ThemeStore, apply_to_ctk, installed_font_families
from v2.ui.widgets.data_cascade import DataCascade
from v2.ui.widgets.dialogs import CloseDialog, PromptDialog
from v2.ui.widgets.lcars_widgets import MatrixIds, ThemedButton, ThemedLabel, bold_font
from v2.ui.widgets.update_dialog import UpdateDialog

logger = logging.getLogger(__name__)
POLL_MS = 100
UPDATE_CHECK_DELAY_MS = 3000
SUBMENU_HEIGHT = 28
NAV = (("dashboard", "01 DASHBOARD"), ("history", "02 HISTORIQUE"), ("logs", "03 LOGS"), ("settings", "04 RÉGLAGES"))
SUBMENUS = {"history": HISTORY_SECTIONS, "settings": SETTINGS_SECTIONS}


@dataclass
class AppDeps:
    """Tout ce que l'application reçoit de `v2/app.py` (la racine de composition)."""

    settings: Settings
    storage: SqliteStorage
    bus: EventBus
    controller: AppController
    prompts: PromptBroker
    theme_store: ThemeStore
    paths: AppPaths
    log_queue: "queue.Queue[tuple[str, str]]"
    reload_settings: Callable[[], tuple[Settings, str | None]]  # relit .env et l'applique au bot
    on_quit: Callable[[], None]
    check_update: Callable[[], UpdateInfo] = check_for_update
    install_update: Callable[..., str] = download_and_install_update
    auto_update_check: bool = False  # activé par la racine de composition : jamais de réseau dans les tests


class App(ctk.CTk):
    def __init__(self, deps: AppDeps) -> None:
        super().__init__()
        self.deps = deps
        self.title(f"SignalBot V2 - v{__version__}")
        self.geometry("1180x740")
        self.minsize(1180, 740)
        self.settings = deps.settings
        self.controller = deps.controller
        self.ids = MatrixIds()
        self.log_buffer = LogBuffer()
        self.alert = AlertTracker()
        self.cascade_model = CascadeModel()
        self.sysstats = SystemStats()
        self.market = CascadeInputs()
        self.page, self.sections = "dashboard", {"history": "journal", "settings": "appearance"}
        self.pages: dict[str, Any] = {}
        self._submenus: dict[str, Any] = {}
        self._nav_buttons: dict[str, ThemedButton] = {}
        self._sub_buttons: dict[tuple[str, str], ThemedButton] = {}
        self._last_cascade = 0.0
        self._last_state = ""
        self._close_dialog: CloseDialog | None = None
        self.pump = UiEventPump(deps.bus)
        self.pump.on(ev.MarketUpdated, self._on_market)
        self.pump.on(ev.Event, self._on_any_event)
        self.pump.on(ev.EmergencyCompleted, lambda _e: self._sync_emergency())
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)
        self._apply_theme(deps.settings.ui_theme)
        deps.prompts.attach()
        self.protocol("WM_DELETE_WINDOW", self._on_closing)
        self._jobs: set[str] = set()
        self._schedule(POLL_MS, self._poll)
        if deps.auto_update_check:
            self._schedule(UPDATE_CHECK_DELAY_MS, self._start_update_check)

    def _schedule(self, delay_ms: int, func: Callable[[], None]) -> None:
        """`after` suivi : tout est annulé à la destruction (aucun callback orphelin)."""
        job = ""

        def run() -> None:
            self._jobs.discard(job)
            func()

        job = self.after(delay_ms, run)
        self._jobs.add(job)

    def destroy(self) -> None:
        for job in list(self._jobs):
            try:
                self.after_cancel(job)
            except Exception:
                pass
        self._jobs.clear()
        super().destroy()

    # ------------------------------------------------------------------ thème et construction

    def _apply_theme(self, name: str) -> None:
        self.theme: Theme = self.deps.theme_store.build(name, installed_font_families)
        apply_to_ctk(self.theme)
        self.configure(fg_color=self.theme["bg"])
        for child in self.winfo_children():
            child.destroy()
        self._build_ui()

    def set_theme(self, name: str) -> None:
        self._schedule(30, lambda: self._apply_theme(name))  # hors du callback du bouton : évite de détruire un widget actif

    def _context(self) -> PageContext:
        return PageContext(
            theme=self.theme, ids=self.ids, storage=self.deps.storage, controller=self.controller,
            get_settings=lambda: self.settings, reload_settings=self._reload_settings, set_theme=self.set_theme,
            on_accounts_changed=self._refresh_counts, log_buffer=self.log_buffer, log_queue=self.deps.log_queue,
            theme_store=self.deps.theme_store, paths=self.deps.paths,
            check_update=lambda: self.deps.check_update(), install_update=self._install_update,
        )

    def _build_ui(self) -> None:
        self.ids.reset()
        self.header = DataCascade(self, theme=self.theme, ids=self.ids, version=__version__,
                                  on_toggle=self._toggle_bot, on_clear_alert=self._clear_alert)
        self.header.grid(row=0, column=0, columnspan=2, sticky="ew", padx=2, pady=2)
        self._build_sidebar()
        ctx = self._context()
        self.pages = {"dashboard": DashboardPage(self, ctx), "history": HistoryPage(self, ctx),
                      "logs": LogsPage(self, ctx), "settings": SettingsPage(self, ctx)}
        for frame in self.pages.values():
            frame.grid(row=1, column=1, sticky="nsew", padx=(10, 2), pady=(6, 2))
        self._build_footer()
        self._last_state = ""
        self._refresh_counts()
        self.navigate(self.page, self.sections.get(self.page))

    def _build_sidebar(self) -> None:
        t = self.theme
        sidebar = ctk.CTkFrame(self, width=210, corner_radius=2 if t.picard else 0, fg_color="transparent")
        sidebar.grid(row=1, column=0, sticky="ns", padx=(2, 0), pady=(6, 2))
        sidebar.grid_propagate(False)
        self._nav_buttons, self._submenus, self._sub_buttons = {}, {}, {}
        for page, label in NAV:
            button = ThemedButton(sidebar, theme=t, kind="pill", text=label, width=196, height=38, anchor="w",
                                  command=lambda p=page: self.navigate(p))
            button.pack(pady=(4, 1))
            self._nav_buttons[page] = button
            if page in SUBMENUS:
                self._build_submenu(sidebar, page)

    def _build_submenu(self, sidebar: Any, page: str) -> None:
        """Sous-boutons compacts (28 px, police 10, pady 1) ; liseré cyan latéral sous PICARD."""
        t = self.theme
        holder = ctk.CTkFrame(sidebar, fg_color="transparent", corner_radius=0)
        for key, label in SUBMENUS[page]:
            line = ctk.CTkFrame(holder, fg_color="transparent", corner_radius=0)
            line.pack(fill="x", pady=1)
            if t.picard:
                ctk.CTkFrame(line, width=4, height=SUBMENU_HEIGHT, fg_color=t["accent"], corner_radius=0).pack(side="left", padx=(6, 2))
            button = ThemedButton(line, theme=t, kind="flatside", text=label, width=176 if t.picard else 184,
                                  height=SUBMENU_HEIGHT, anchor="w", font=ctk.CTkFont(family=t.font, size=10, weight="bold"),
                                  command=lambda p=page, k=key: self.navigate(p, k))
            button.pack(side="left", padx=2)
            self._sub_buttons[(page, key)] = button
        self._submenus[page] = holder

    # ------------------------------------------------------------------ navigation

    def navigate(self, page: str, section: str | None = None) -> None:
        self.page = page
        if section:
            self.sections[page] = section
        for name, frame in self.pages.items():
            frame.grid() if name == page else frame.grid_remove()
        view = self.pages[page]
        if hasattr(view, "show_section") and page in self.sections:
            view.show_section(self.sections[page])
        elif hasattr(view, "refresh"):
            view.refresh()
        t = self.theme
        for name, button in self._nav_buttons.items():
            active = name == page
            button.configure(fg_color=t["nav_active"] if active else t["btn"],
                             text_color=t["on_accent"] if active else t["btn_text"])
        for name, holder in self._submenus.items():
            holder.pack_forget()
            if name == page:
                holder.pack(after=self._nav_buttons[name], fill="x")
        for (name, key), button in self._sub_buttons.items():
            current = name == page and self.sections.get(name) == key
            button.configure(text_color=t["bright_blue"] if current and t.picard else (t["accent"] if current else t["btn_text"]))

    # ------------------------------------------------------------------ footer

    def _build_footer(self) -> None:
        t = self.theme
        footer = ctk.CTkFrame(self, fg_color="transparent", corner_radius=0)
        footer.grid(row=2, column=0, columnspan=2, sticky="ew", padx=2, pady=2)
        footer.grid_columnconfigure(1, weight=1)
        ThemedLabel(footer, theme=t, text="SYS-ONLINE", width=200, height=34, corner_radius=16 if t.lcars else 0,
                    fg_color=t["warn"] if t.lcars else "transparent", text_color="#000000" if t.lcars else t["text"],
                    font=bold_font(t)).grid(row=0, column=0, padx=2)
        strip = ctk.CTkFrame(footer, height=18, corner_radius=0, fg_color=t["accent_dim"] if t.picard else t["accent"])
        strip.grid(row=0, column=1, sticky="ew", padx=2)
        self.close_all_button = ThemedButton(
            footer, theme=t, ids=None, kind="pill", text="47-OMEGA // CLOSE ALL", width=210, height=40,
            command=self._close_all, fg_color=t["alert"], hover_color=t["alert_hover"], text_color=t["on_alert"])
        self.close_all_button.grid(row=0, column=2, padx=2)
        self._sync_emergency()

    def _close_all(self) -> None:
        if self.controller.emergency_busy:
            return
        if not messagebox.askyesno("Fermeture d'urgence", "Fermer TOUTES les positions et annuler tous les ordres en attente "
                                   "du bot sur tous les comptes (y compris [LIVE]) ?", icon="warning"):
            return
        if self.controller.emergency():
            self._sync_emergency()

    def _sync_emergency(self) -> None:
        button = getattr(self, "close_all_button", None)
        if button is not None and button.winfo_exists():
            button.configure(state="disabled" if self.controller.emergency_busy else "normal")

    # ------------------------------------------------------------------ événements et boucle

    def _toggle_bot(self) -> None:
        self.controller.toggle()

    def _clear_alert(self) -> None:
        self.alert.clear()
        self.header.set_alert(False)

    def _on_market(self, event: ev.MarketUpdated) -> None:
        m = self.market
        m.market_online, m.price, m.week_high, m.week_low = event.online, event.price, event.week_high, event.week_low
        m.market_source = "GC=F"

    def _on_any_event(self, event: ev.Event) -> None:
        if self.alert.on_event(event):
            self.header.set_alert(True, self.alert.level)
        if isinstance(event, (ev.TradeOpened, ev.TradeClosed, ev.EmergencyCompleted)):
            self._refresh_counts()

    def _refresh_counts(self) -> None:
        accounts = self.deps.storage.accounts.list(enabled_only=True)
        self.market.accounts_active = len(accounts)
        self.market.accounts_live = sum(a.live for a in accounts)
        self.market.tracked_trades = len(self.deps.storage.trades.list_open())

    def _reload_settings(self) -> str | None:
        self.settings, error = self.deps.reload_settings()
        self.market.risk_mode = "ENGAGED" if self.settings.trading.risk_mode.name == "ENGAGED" else "STANDARD"
        return error

    def _poll(self) -> None:
        self.pump.drain()
        self.deps.prompts.poll(self._show_prompt)
        logs = self.pages.get("logs")
        for level, _text in (logs.poll() if logs is not None else []):
            if self.alert.on_log(level):
                self.header.set_alert(True, self.alert.level)
        if self.alert.level and not self.alert.active:
            self.header.set_alert(False)  # délai écoulé sans nouvelle erreur : retour au nominal
        state = self.controller.state
        dashboard = self.pages.get("dashboard")
        if dashboard is not None:
            dashboard.sync_test_buttons()
        if state != self._last_state:
            self._last_state = state
            self.header.set_state(state)
        now = time.monotonic()
        if now - self._last_cascade >= 1.0:
            self._last_cascade = now
            self._render_cascade(state)
        self._schedule(POLL_MS, self._poll)

    def _render_cascade(self, state: str) -> None:
        m = self.market
        m.telegram = {"listening": "LISTENING", "stopping": "STOPPING"}.get(state, "IDLE")
        m.cpu, m.mem = self.sysstats.cpu_percent(), self.sysstats.memory_percent()
        m.risk_mode = "ENGAGED" if self.settings.trading.risk_mode.name == "ENGAGED" else "STANDARD"
        self.header.render(self.cascade_model.render(m))

    def _show_prompt(self, request: PromptRequest) -> None:
        PromptDialog(self, self.theme, request)

    # ------------------------------------------------------------------ mises à jour

    def _install_update(self, info: UpdateInfo, progress: Callable[[int, int], None]) -> str:
        """Appel bloquant (thread d'arrière-plan) : l'application s'arrête proprement avant l'installateur."""
        return self.deps.install_update(info, progress, on_before_exit=self.deps.on_quit)

    def _start_update_check(self) -> None:
        run_in_background(self, lambda _progress: self.deps.check_update(), self._on_update_checked, schedule=self._schedule)

    def _on_update_checked(self, info: UpdateInfo | None, error: BaseException | None) -> None:
        if error is not None or info is None:
            logger.debug("Vérification des mises à jour en erreur : %s", error)
        elif info.error:
            logger.info("Vérification des mises à jour impossible : %s", info.error)
        elif not info.available:
            logger.info("SignalBot V2 est à jour (v%s)", info.current_version)
        elif self.deps.storage.trades.list_open():
            logger.info("Mise à jour v%s disponible : proposée plus tard, des trades sont suivis", info.latest_version)
        else:
            logger.info("Mise à jour v%s disponible", info.latest_version)
            UpdateDialog(self, self.theme, info, self._install_update, self._schedule)

    # ------------------------------------------------------------------ fermeture

    def _on_closing(self) -> None:
        if self._close_dialog is not None and self._close_dialog.winfo_exists():
            self._close_dialog.lift()
            return
        self._close_dialog = CloseDialog(self, self.theme, self.controller.state == "listening", self.iconify, self.quit_app)

    def quit_app(self) -> None:
        self.deps.prompts.detach()
        self.pump.close()
        try:
            self.deps.on_quit()
        finally:
            self.destroy()
