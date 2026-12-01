"""Historique : journal d'audit (signaux, ordres, équité/balance lus dans SQLite) et snapshots de marché."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from tkinter import ttk
from typing import Any

import customtkinter as ctk

from v2.ui.context import PageContext
from v2.ui.widgets.lcars_widgets import ThemedButton, ThemedLabel, bold_font

logger = logging.getLogger(__name__)

SECTIONS = (("journal", "47-02.1 // JOURNAL D'AUDIT"), ("snapshots", "47-02.2 // SNAPSHOTS DE MARCHÉ"))
ALL_ACCOUNTS = "Tous les comptes"


def style_treeview(ctx: PageContext) -> None:
    t = ctx.theme
    style = ttk.Style()
    style.theme_use("clam")
    style.configure("V2.Treeview", background=t["textbox"], fieldbackground=t["textbox"], foreground=t["text"],
                    bordercolor=t["accent_dim"], rowheight=22)
    style.configure("V2.Treeview.Heading", background=t["btn"], foreground=t["accent"], relief="flat")
    style.map("V2.Treeview", background=[("selected", t["accent_dim"])], foreground=[("selected", t["on_accent"])])


def make_table(parent: Any, ctx: PageContext, columns: tuple[tuple[str, int], ...], height: int) -> ttk.Treeview:
    style_treeview(ctx)
    table = ttk.Treeview(parent, columns=[c for c, _ in columns], show="headings", height=height, style="V2.Treeview")
    for name, width in columns:
        table.heading(name, text=name)
        table.column(name, width=width, anchor="w", stretch=name in ("Détail", "Signal"))
    return table


def stamp(value: float | None) -> str:
    return datetime.fromtimestamp(value, tz=timezone.utc).astimezone().strftime("%d/%m %H:%M:%S") if value else ""


class HistoryPage(ctk.CTkFrame):
    def __init__(self, master: Any, ctx: PageContext) -> None:
        super().__init__(master, corner_radius=0, fg_color="transparent")
        self.ctx = ctx
        self.section = "journal"
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.views = {"journal": self._build_journal(), "snapshots": self._build_snapshots()}
        self.show_section("journal")

    def show_section(self, key: str) -> None:
        self.section = key
        for name, view in self.views.items():
            view.grid_forget() if name != key else view.grid(row=0, column=0, sticky="nsew")
        self.refresh()

    def refresh(self) -> None:
        (self._refresh_journal if self.section == "journal" else self._refresh_snapshots)()

    # ------------------------------------------------------------------ journal d'audit

    def _build_journal(self) -> ctk.CTkFrame:
        t, view = self.ctx.theme, ctk.CTkFrame(self, fg_color="transparent")
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(3, weight=1)
        bar = ctk.CTkFrame(view, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.account_var = ctk.StringVar(value=ALL_ACCOUNTS)
        self.account_menu = ctk.CTkOptionMenu(bar, values=[ALL_ACCOUNTS], variable=self.account_var,
                                              command=lambda _v: self._refresh_journal(), width=260)
        self.account_menu.pack(side="left")
        ThemedButton(bar, theme=t, ids=self.ctx.ids, text="Actualiser", width=140, command=self.refresh).pack(side="left", padx=8)
        self.status = ThemedLabel(bar, theme=t, text="", anchor="w")
        self.status.pack(side="left", padx=8)
        self.equity_box = ctk.CTkFrame(view, height=210)
        self.equity_box.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        self.equity_canvas: Any = None
        signals = ctk.CTkFrame(view, fg_color="transparent")
        signals.grid(row=2, column=0, sticky="ew")
        signals.grid_columnconfigure(0, weight=1)
        self.signal_table = make_table(signals, self.ctx, (("Heure", 100), ("Signal", 220), ("Statut", 90), ("Détail", 380)), 5)
        self.signal_table.grid(row=0, column=0, sticky="ew")
        orders = ctk.CTkFrame(view, fg_color="transparent")
        orders.grid(row=3, column=0, sticky="nsew", pady=(6, 0))
        orders.grid_columnconfigure(0, weight=1)
        orders.grid_rowconfigure(0, weight=1)
        self.order_table = make_table(orders, self.ctx, (
            ("Heure", 100), ("Compte", 110), ("Ordre", 80), ("Lots", 60), ("Prix", 80), ("Ticket", 80),
            ("Retcode", 70), ("Détail", 300)), 10)
        self.order_table.grid(row=0, column=0, sticky="nsew")
        return view

    def _accounts_by_label(self) -> dict[str, int | None]:
        labels: dict[str, int | None] = {ALL_ACCOUNTS: None}
        for a in self.ctx.storage.accounts.list():
            labels[f"{a.badge} {a.name} #{a.login}"] = a.login
        return labels

    def _refresh_journal(self) -> None:
        storage = self.ctx.storage
        labels = self._accounts_by_label()
        self.account_menu.configure(values=list(labels))
        if self.account_var.get() not in labels:
            self.account_var.set(ALL_ACCOUNTS)
        login = labels[self.account_var.get()]
        names = {a.login: a.name for a in storage.accounts.list()}
        self._fill(self.signal_table, [(stamp(s["received_at"]), s["signal_id"], s["status"], s["detail"] or s["raw_text"][:90].replace("\n", " "))
                                       for s in storage.signals.recent(100)])
        orders = storage.orders.recent(200, login)
        self._fill(self.order_table, [(stamp(o["created_at"]), names.get(o["account_login"], o["account_login"]), o["label"],
                                       f"{o['lots']:g}", f"{o['fill_price'] or o['price']:g}", o["ticket"] or "", o["retcode"] or "",
                                       "OK" if o["ok"] else o["message"]) for o in orders])
        self._draw_equity(login, names)
        self.status.configure(text=f"{len(orders)} ordre(s) affiché(s)")

    @staticmethod
    def _fill(table: ttk.Treeview, rows: list[tuple[Any, ...]]) -> None:
        table.delete(*table.get_children())
        for row in rows:
            table.insert("", "end", values=row)

    def _figure(self, parent: Any, height: float) -> tuple[Any, Any, Any]:
        """(figure, axes, canvas) matplotlib aux couleurs du thème ; matplotlib n'est importé qu'ici (à la demande)."""
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure

        t = self.ctx.theme
        figure = Figure(figsize=(7, height), dpi=90, facecolor=t["panel"])
        axes = figure.add_subplot(111)
        axes.set_facecolor(t["textbox"])
        for spine in axes.spines.values():
            spine.set_color(t["accent_dim"])
        axes.tick_params(colors=t["text"], labelsize=8)
        axes.grid(color=t["grid"], linewidth=0.5)
        figure.subplots_adjust(left=0.08, right=0.985, top=0.93, bottom=0.2)
        canvas = FigureCanvasTkAgg(figure, master=parent)
        return figure, axes, canvas

    def _draw_equity(self, login: int | None, names: dict[int, str]) -> None:
        for child in self.equity_box.winfo_children():
            child.destroy()
        t = self.ctx.theme
        logins = [login] if login else list(names)
        series = {lg: self.ctx.storage.risk.equity_history(lg) for lg in logins}
        series = {lg: pts for lg, pts in series.items() if pts}
        if not series:
            ThemedLabel(self.equity_box, theme=t, text="Aucun point d'équité : il s'enregistre à chaque signal traité.",
                        text_color=t["accent_dim"]).pack(expand=True)
            return
        try:
            _, axes, canvas = self._figure(self.equity_box, 2.2)
        except ImportError:
            ThemedLabel(self.equity_box, theme=t, text="matplotlib indisponible : graphique désactivé.").pack(expand=True)
            return
        palette = [t["accent"], t["ok"], t["warn"], t["alert"]]
        for i, (lg, points) in enumerate(series.items()):
            times = [datetime.fromtimestamp(p[0], tz=timezone.utc) for p in points]
            color = palette[i % len(palette)]
            axes.plot(times, [p[1] for p in points], color=color, linewidth=1.6, label=f"{names.get(lg, lg)} équité")
            if login:
                axes.plot(times, [p[2] for p in points], color=t["text"], linewidth=1.0, linestyle="--", label="solde")
        axes.legend(fontsize=7, facecolor=t["panel"], edgecolor=t["accent_dim"], labelcolor=t["text"])
        canvas.get_tk_widget().pack(fill="both", expand=True)

    # ------------------------------------------------------------------ snapshots de marché

    def _build_snapshots(self) -> ctk.CTkFrame:
        t, view = self.ctx.theme, ctk.CTkFrame(self, fg_color="transparent")
        view.grid_columnconfigure(1, weight=1)
        view.grid_rowconfigure(1, weight=1)
        ThemedLabel(view, theme=t, text="50 derniers trades : bougies M5 prises à l'exécution", anchor="w",
                    font=bold_font(t, 14)).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        side = ctk.CTkFrame(view, fg_color="transparent")
        side.grid(row=1, column=0, sticky="ns", padx=(0, 8))
        self.snapshot_table = make_table(side, self.ctx, (("Détail", 300),), 18)
        self.snapshot_table.grid(row=0, column=0, sticky="ns")
        self.snapshot_table.bind("<<TreeviewSelect>>", self._select_snapshot)
        self.snapshot_box = ctk.CTkFrame(view)
        self.snapshot_box.grid(row=1, column=1, sticky="nsew")
        self._snapshot_paths: dict[str, Any] = {}
        return view

    def _refresh_snapshots(self) -> None:
        infos = self.ctx.storage.snapshots.list()
        self.snapshot_table.delete(*self.snapshot_table.get_children())
        self._snapshot_paths = {}
        for info in infos:
            item = self.snapshot_table.insert("", "end", values=(info.label,))
            self._snapshot_paths[item] = info.path
        for child in self.snapshot_box.winfo_children():
            child.destroy()
        ThemedLabel(self.snapshot_box, theme=self.ctx.theme, text="Sélectionnez un snapshot." if infos else "Aucun snapshot pour l'instant.",
                    text_color=self.ctx.theme["accent_dim"]).pack(expand=True)

    def _select_snapshot(self, _event: Any = None) -> None:
        selected = self.snapshot_table.selection()
        path = self._snapshot_paths.get(selected[0]) if selected else None
        if path is None:
            return
        t = self.ctx.theme
        for child in self.snapshot_box.winfo_children():
            child.destroy()
        try:
            data = self.ctx.storage.snapshots.load(path)
            _, axes, canvas = self._figure(self.snapshot_box, 4.2)
        except (OSError, ValueError, ImportError) as exc:
            ThemedLabel(self.snapshot_box, theme=t, text=f"Snapshot illisible : {exc}").pack(expand=True)
            return
        candles = data.get("candles", [])
        axes.plot(range(len(candles)), [c["close"] for c in candles], color=t["accent"], linewidth=1.6, label="clôture M5")
        axes.fill_between(range(len(candles)), [c["low"] for c in candles], [c["high"] for c in candles], color=t["accent_dim"], alpha=0.25)
        axes.axhline(data.get("entry_price", 0), color=t["text"], linestyle="--", linewidth=1, label="entrée")
        axes.axhline(data.get("stop_loss", 0), color=t["alert"], linestyle=":", linewidth=1.2, label="SL")
        for i, tp in enumerate(data.get("take_profits", []), start=1):
            axes.axhline(tp, color=t["ok"], linestyle=":", linewidth=1.2, label=f"TP{i}")
        axes.set_title(f"{data.get('action', '')} {data.get('symbol', '')} · {data.get('lots', 0):g} lots", color=t["text"], fontsize=9)
        axes.legend(fontsize=7, facecolor=t["panel"], edgecolor=t["accent_dim"], labelcolor=t["text"])
        canvas.get_tk_widget().pack(fill="both", expand=True)
