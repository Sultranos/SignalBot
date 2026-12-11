"""Réglages > Exécution & Marché : Break-Even, slippage, horaires, filtre de spread et système MT5 (écriture du `.env`)."""
from __future__ import annotations

from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Any

import customtkinter as ctk

from v2 import __version__
from v2.config.envfile import format_bool, update_env_file
from v2.config.settings import DEFAULT_MT5_PATH, MAX_MAGIC_NUMBER
from v2.core.risk import parse_hours_range
from v2.core.updater import UpdateInfo
from v2.ui.background import percent, run_in_background
from v2.ui.context import PageContext
from v2.ui.widgets.lcars_widgets import ThemedButton, ThemedLabel, bold_font


class ExecutionSection(ctk.CTkFrame):
    def __init__(self, master: Any, ctx: PageContext) -> None:
        super().__init__(master, fg_color="transparent")
        self.ctx, t = ctx, ctx.theme
        settings = ctx.get_settings()
        trading = settings.trading
        self.be_var = ctk.BooleanVar(value=trading.be_auto_enabled)
        self.hours_var = ctk.BooleanVar(value=trading.trading_hours_enabled)

        self._title("EXÉCUTION & BREAK-EVEN")
        self._switch("Break-Even automatique au TP1", self.be_var)
        self.be_offset = self._entry("Offset Break-Even (pips)", f"{trading.be_offset_pips:g}",
                                     "Coussin au-dessus (BUY) ou au-dessous (SELL) du prix d'entrée. 1 pip = 10 points.")
        self.deviation = self._entry("Slippage max (points)", str(trading.deviation),
                                     "Écart de prix maximal toléré à l'envoi d'un ordre (MAX_DEVIATION_POINTS).")

        self._title("HORAIRES & FILTRE SPREAD")
        self._switch("Limiter les signaux à une plage horaire", self.hours_var)
        self.hours = self._entry("Plage horaire (HH:MM-HH:MM)", trading.trading_hours_range,
                                 "Heure locale de cet ordinateur. Une plage qui passe minuit (22:00-06:00) est acceptée.")
        self.spread = self._entry("Spread max (points)", str(trading.max_spread_points),
                                  "0 = désactivé. Au-dessus de ce spread, l'ouverture est refusée.")

        self._title("SYSTÈME MT5")
        self.path = self._entry("Terminal MT5 (terminal64.exe)", settings.base_terminal or DEFAULT_MT5_PATH,
                                "Terminal standard utilisé par le 1er compte actif ; vide = chemin par défaut.", width=420)
        ThemedButton(self.path.master, theme=t, ids=ctx.ids, text="Parcourir…", width=130, command=self.browse).pack(side="left", padx=8)
        self.magic = self._entry("Magic Number", str(settings.mt5_magic_number),
                                 "Identifie les ordres du bot. Ne le changez pas avec des positions ouvertes : "
                                 "elles ne seraient plus gérées (fermeture d'urgence, SL).")

        actions = ctk.CTkFrame(self, fg_color="transparent")
        actions.pack(anchor="w", pady=14)
        ThemedButton(actions, theme=t, ids=ctx.ids, text="Enregistrer", width=170, command=self.save).pack(side="left")
        self.message = ThemedLabel(actions, theme=t, text="", anchor="w", justify="left", wraplength=560)
        self.message.pack(side="left", padx=12)

        self._title("MISES À JOUR")
        ThemedLabel(self, theme=t, text=f"Version actuelle : v{__version__}", anchor="w").pack(anchor="w")
        update_row = ctk.CTkFrame(self, fg_color="transparent")
        update_row.pack(anchor="w", pady=6)
        self.update_button = ThemedButton(update_row, theme=t, ids=ctx.ids, text="Vérifier les mises à jour", width=260,
                                          command=self.check_updates)
        self.update_button.pack(side="left")
        self.update_message = ThemedLabel(update_row, theme=t, text="", anchor="w", justify="left", wraplength=460)
        self.update_message.pack(side="left", padx=12)
        self.update_progress = ctk.CTkProgressBar(self, width=460)  # affichée pendant le téléchargement seulement

    # ------------------------------------------------------------------ construction

    def _title(self, text: str) -> None:
        ThemedLabel(self, theme=self.ctx.theme, text=text, font=bold_font(self.ctx.theme, 16), anchor="w").pack(anchor="w", pady=(16, 6))

    def _switch(self, label: str, variable: ctk.BooleanVar) -> None:
        ctk.CTkSwitch(self, text=label, variable=variable).pack(anchor="w", pady=4)

    def _entry(self, label: str, value: str, help_text: str, width: int = 160) -> ctk.CTkEntry:
        block = ctk.CTkFrame(self, fg_color="transparent")
        block.pack(anchor="w", fill="x", pady=3)
        line = ctk.CTkFrame(block, fg_color="transparent")
        line.pack(anchor="w")
        ThemedLabel(line, theme=self.ctx.theme, text=label, width=260, anchor="w").pack(side="left")
        entry = ctk.CTkEntry(line, width=width)
        entry.insert(0, value)
        entry.pack(side="left")
        ThemedLabel(block, theme=self.ctx.theme, text=help_text, anchor="w", justify="left", wraplength=640,
                    text_color=self.ctx.theme["accent_dim"]).pack(anchor="w")
        return entry

    # ------------------------------------------------------------------ actions

    def browse(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Choisir terminal64.exe", filetypes=[("Terminal MetaTrader 5", "terminal64.exe"), ("Exécutables", "*.exe")])
        if chosen:
            self.path.delete(0, "end")
            self.path.insert(0, str(Path(chosen)))

    def collect(self) -> dict[str, str | None]:
        """Valeurs `.env` validées ; ValueError avec un message lisible pour la première saisie invalide."""
        values: dict[str, str | None] = {"BE_AUTO_ENABLED": format_bool(self.be_var.get()),
                                         "TRADING_HOURS_ENABLED": format_bool(self.hours_var.get())}
        try:
            offset = float(self.be_offset.get().strip().replace(",", "."))
            if not 0 <= offset < 1000:
                raise ValueError
        except ValueError:
            raise ValueError("Offset Break-Even invalide (nombre en pips, 0 ou plus)") from None
        values["BE_OFFSET_PIPS"] = f"{offset:g}"
        values["MAX_DEVIATION_POINTS"] = str(self._integer(self.deviation, "Slippage max", 0, 10_000))
        try:
            start, end = parse_hours_range(self.hours.get())
        except ValueError as exc:
            raise ValueError(f"Plage horaire invalide : {exc}") from None
        values["TRADING_HOURS_RANGE"] = f"{start:%H:%M}-{end:%H:%M}"
        values["MAX_SPREAD_POINTS"] = str(self._integer(self.spread, "Spread max", 0, 100_000))
        magic = self._integer(self.magic, "Magic Number", 1, MAX_MAGIC_NUMBER)
        if magic != self.ctx.get_settings().mt5_magic_number and self.ctx.storage.trades.list_open():
            raise ValueError("Magic Number : impossible de le modifier tant que des trades sont suivis")
        values["MT5_MAGIC_NUMBER"] = str(magic)
        path = self.path.get().strip().strip('"')
        if path and path != self.ctx.get_settings().base_terminal and not Path(path).is_file():  # inchangé : jamais bloquant
            raise ValueError(f"Terminal MT5 introuvable : {path}")
        values["MT5_DEFAULT_PATH"] = path or None
        values["MT5_PATH"] = None  # ancien nom du réglage : remplacé par MT5_DEFAULT_PATH
        values["DEFAULT_DEVIATION"] = None  # ancien nom de MAX_DEVIATION_POINTS
        return values

    @staticmethod
    def _integer(entry: ctk.CTkEntry, label: str, low: int, high: int) -> int:
        raw = entry.get().strip()
        if not raw.lstrip("-").isdigit() or not low <= int(raw) <= high:
            raise ValueError(f"{label} invalide (entier de {low} à {high})")
        return int(raw)

    def save(self) -> None:
        t = self.ctx.theme
        try:
            values = self.collect()
            update_env_file(self.ctx.paths.env_file, values)
        except ValueError as exc:
            self.message.configure(text=str(exc), text_color=t["alert"])
            return
        except OSError as exc:
            self.message.configure(text=f"Écriture impossible : {exc}", text_color=t["alert"])
            return
        error = self.ctx.reload_settings()
        self.message.configure(text=error or "Réglages enregistrés et appliqués", text_color=t["alert"] if error else t["ok"])

    # ------------------------------------------------------------------ mises à jour

    def _say(self, text: str, color: str) -> None:
        self.update_message.configure(text=text, text_color=self.ctx.theme[color])

    def check_updates(self) -> None:
        if self.ctx.check_update is None:
            return
        self.update_button.configure(state="disabled")
        self._say("Vérification en cours…", "text")
        run_in_background(self, lambda _progress: self.ctx.check_update(), self._checked)

    def _checked(self, info: UpdateInfo | None, error: BaseException | None) -> None:
        self.update_button.configure(state="normal")
        if error is not None or info is None:
            self._say(f"Vérification impossible : {error}", "alert")
        elif info.error:
            self._say(f"Vérification impossible : {info.error}", "alert")
        elif not info.available:
            self._say(f"Vous êtes à jour (v{info.current_version})", "ok")
        elif self.ctx.storage.trades.list_open():
            self._say(f"v{info.latest_version} disponible : terminez d'abord les trades suivis, l'application doit redémarrer", "warn")
        elif messagebox.askyesno("Mise à jour disponible", f"Installer la version v{info.latest_version} (actuelle : v{info.current_version}) ?\n\n"
                                 "L'application va se fermer puis redémarrer."):
            self._install(info)
        else:
            self._say(f"v{info.latest_version} disponible", "warn")

    def _install(self, info: UpdateInfo) -> None:
        install = self.ctx.install_update
        if install is None:
            return
        self.update_button.configure(state="disabled")
        self.update_progress.set(0)
        self.update_progress.pack(anchor="w", pady=4)
        self._say("Téléchargement… 0 %", "text")
        run_in_background(self, lambda progress: install(info, progress), self._installed, self._progressed)

    def _progressed(self, done: int, total: int) -> None:
        self.update_progress.set(percent(done, total) / 100)
        self._say(f"Téléchargement… {percent(done, total)} %", "text")

    def _installed(self, outcome: str | None, error: BaseException | None) -> None:
        self.update_button.configure(state="normal")
        self.update_progress.pack_forget()
        if error is not None:
            self._say(f"Mise à jour impossible : {error}", "alert")
        elif outcome == "browser":
            self._say("Page de la release ouverte dans le navigateur", "ok")
        else:
            self._say("Installation en cours…", "ok")
