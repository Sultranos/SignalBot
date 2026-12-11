"""Réglages : conteneur des sous-vues Apparence / Telegram & Symboles / Risk Management / Exécution & Système."""
from __future__ import annotations

from typing import Any

import customtkinter as ctk

from v2.config.envfile import update_env_file
from v2.core.models import RiskMode
from v2.core.risk import positions_in_engaged_mode
from v2.ui.context import PageContext
from v2.ui.pages.settings_appearance import AppearanceSection
from v2.ui.pages.settings_execution import ExecutionSection
from v2.ui.pages.settings_telegram import TelegramSection
from v2.ui.widgets.lcars_widgets import ThemedButton, ThemedLabel, bold_font, mono_font

SECTIONS = (("appearance", "47-04.1 // APPARENCE"), ("telegram", "47-04.2 // TELEGRAM & SYMBOLES"),
            ("risk", "47-04.3 // RISK MANAGEMENT"), ("execution", "47-04.4 // EXÉCUTION & SYSTÈME"))


class RiskSection(ctk.CTkFrame):
    def __init__(self, master: Any, ctx: PageContext) -> None:
        super().__init__(master, fg_color="transparent")
        self.ctx, t = ctx, ctx.theme
        trading = ctx.get_settings().trading
        ThemedLabel(self, theme=t, text="MODE DE RISQUE", font=bold_font(t, 16), anchor="w").pack(anchor="w", pady=(0, 8))
        self.mode_var = ctk.StringVar(value=trading.risk_mode.value)
        ctk.CTkRadioButton(self, text="Mode Standard (SPLIT) : le risque du compte est divisé entre les fractions",
                           value=RiskMode.STANDARD.value, variable=self.mode_var, command=self.refresh_preview).pack(anchor="w", pady=3)
        ctk.CTkRadioButton(self, text="Mode Engagé (FIXED_PER_TRADE) : N % fixe par position",
                           value=RiskMode.ENGAGED.value, variable=self.mode_var, command=self.refresh_preview).pack(anchor="w", pady=3)
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(anchor="w", pady=8)
        ThemedLabel(row, theme=t, text="Risque par position (mode Engagé), en %").pack(side="left")
        self.risk_entry = ctk.CTkEntry(row, width=80)
        self.risk_entry.insert(0, f"{trading.fixed_trade_risk_pct:g}")
        self.risk_entry.pack(side="left", padx=8)
        self.risk_entry.bind("<KeyRelease>", lambda _e: self.refresh_preview())
        ThemedLabel(self, theme=t, anchor="w", justify="left", wraplength=640, text_color=t["warn"],
                    text="Plafonnement automatique : le risque TOTAL d'un signal ne dépasse jamais le plafond du profil du compte. "
                         "Si N % × nombre de positions dépasse ce plafond, N est réduit à plafond ÷ positions.").pack(anchor="w", pady=(2, 6))
        self.preview = ThemedLabel(self, theme=t, anchor="w", justify="left", font=mono_font(11))
        self.preview.pack(anchor="w", fill="x", pady=4)
        actions = ctk.CTkFrame(self, fg_color="transparent")
        actions.pack(anchor="w", pady=10)
        ThemedButton(actions, theme=t, ids=ctx.ids, text="Sauvegarder", width=170, command=self.save).pack(side="left")
        self.message = ThemedLabel(actions, theme=t, text="")
        self.message.pack(side="left", padx=12)
        self.refresh_preview()

    def _parse_pct(self) -> float | None:
        try:
            pct = float(self.risk_entry.get().strip().replace(",", "."))
        except ValueError:
            return None
        return pct if 0 < pct < 100 else None

    def refresh_preview(self) -> None:
        """Risque effectif par position pour chaque compte (hypothèse : signal à 2 TP, donc 3 positions)."""
        pct, engaged = self._parse_pct(), self.mode_var.get() == RiskMode.ENGAGED.value
        lines = []
        for a in self.ctx.storage.accounts.list():
            if not engaged:
                lines.append(f"{a.badge} {a.name}: STANDARD → {a.max_risk_per_trade_pct:g}% du capital au total")
            elif pct is None:
                lines.append(f"{a.badge} {a.name}: pourcentage invalide")
            else:
                n = positions_in_engaged_mode(2)
                eff = min(pct, a.max_risk_per_trade_pct / n)
                note = f"  (réduit : plafond {a.max_risk_per_trade_pct:g}%)" if eff < pct else ""
                lines.append(f"{a.badge} {a.name}: {eff:.2f}% × {n} positions = {eff * n:.2f}% au total{note}")
        self.preview.configure(text="\n".join(lines) or "Aucun compte configuré.")

    def save(self) -> None:
        pct, t = self._parse_pct(), self.ctx.theme
        if pct is None:
            self.message.configure(text="Pourcentage invalide (entre 0 et 100)", text_color=t["alert"])
            return
        try:
            update_env_file(self.ctx.paths.env_file, {"RISK_MODE": self.mode_var.get(), "FIXED_TRADE_RISK_PCT": f"{pct / 100:g}"})
        except OSError as exc:
            self.message.configure(text=f"Écriture impossible : {exc}", text_color=t["alert"])
            return
        error = self.ctx.reload_settings()
        self.message.configure(text=error or "Paramètres de risque sauvegardés et appliqués",
                               text_color=t["alert"] if error else t["ok"])


class SettingsPage(ctk.CTkFrame):
    def __init__(self, master: Any, ctx: PageContext) -> None:
        super().__init__(master, corner_radius=0, fg_color="transparent")
        self.ctx = ctx
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.views: dict[str, ctk.CTkFrame] = {}
        for key, cls in (("appearance", AppearanceSection), ("telegram", TelegramSection), ("risk", RiskSection),
                         ("execution", ExecutionSection)):
            scroll = ctk.CTkScrollableFrame(self, fg_color="transparent")
            cls(scroll, ctx).pack(fill="both", expand=True, padx=8, pady=8)
            self.views[key] = scroll
        self.show_section("appearance")

    def show_section(self, key: str) -> None:
        for name, view in self.views.items():
            view.grid_forget() if name != key else view.grid(row=0, column=0, sticky="nsew")
