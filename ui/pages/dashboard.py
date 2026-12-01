"""Dashboard : comptes MT5 avec activation, badge explicite [LIVE] / [DEMO], profil de risque et ordre de réaction."""
from __future__ import annotations

import logging
from tkinter import messagebox
from typing import Any

import customtkinter as ctk

from v2.config.profiles import AccountValidationError, PROFILES
from v2.core.models import AccountConfig
from v2.storage.secrets import SecretStoreError
from v2.ui.context import PageContext
from v2.ui.widgets.dialogs import AccountDialog
from v2.ui.widgets.lcars_widgets import ThemedButton, ThemedLabel, bold_font, mono_font

logger = logging.getLogger(__name__)

TEST_LABEL = "TEST MT5"

class DashboardPage(ctk.CTkFrame):
    def __init__(self, master: Any, ctx: PageContext) -> None:
        super().__init__(master, corner_radius=0, fg_color="transparent")
        self.ctx = ctx
        self.rows: list[ctk.CTkFrame] = []
        self.test_buttons: dict[int, ThemedButton] = {}
        self._testing: frozenset[int] = frozenset()
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ThemedLabel(bar, theme=ctx.theme, text="Comptes MT5 // ordre de réaction", font=bold_font(ctx.theme, 18)).pack(side="left")
        ThemedButton(bar, theme=ctx.theme, ids=ctx.ids, text="Ajouter un compte", kind="pill", command=self.add_account).pack(side="right")
        self.list_frame = ctk.CTkScrollableFrame(self)
        self.list_frame.grid(row=1, column=0, sticky="nsew")
        self.list_frame.grid_columnconfigure(2, weight=1)
        self.footnote = ThemedLabel(self, theme=ctx.theme, anchor="w", font=mono_font(11), text_color=ctx.theme["accent_dim"],
                                    text="Le premier de la liste réagit en premier. Un compte [LIVE] est un compte RÉEL : plafonds stricts.")
        self.footnote.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        self.refresh()

    # ------------------------------------------------------------------ affichage

    def refresh(self) -> None:
        """Reconstruit la liste (uniquement sur action de l'utilisateur, jamais à chaque tick)."""
        for row in self.rows:
            row.destroy()
        self.rows = []
        self.test_buttons = {}
        self._testing = frozenset()  # les nouveaux boutons sont resynchronisés au prochain tick
        accounts = self.ctx.storage.accounts.list()
        if not accounts:
            empty = ThemedLabel(self.list_frame, theme=self.ctx.theme, text="Aucun compte configuré.")
            empty.grid(row=0, column=0, padx=12, pady=12)
            self.rows.append(empty)  # type: ignore[arg-type]
            return
        for index, account in enumerate(accounts):
            self._build_row(index, account, first=index == 0)

    def _build_row(self, index: int, account: AccountConfig, first: bool) -> None:
        t = self.ctx.theme
        row = ctk.CTkFrame(self.list_frame, corner_radius=t["btn_radius"], border_width=1,
                           border_color=t["alert"] if account.live else t["accent_dim"])
        row.grid(row=index, column=0, columnspan=8, sticky="ew", pady=3, padx=2)
        row.grid_columnconfigure(3, weight=1)
        var = ctk.BooleanVar(value=account.enabled)
        ctk.CTkSwitch(row, text="", width=46, variable=var,
                      command=lambda a=account, v=var: self._toggle(a, v)).grid(row=0, column=0, rowspan=2, padx=8, pady=6)
        live = account.live
        ThemedLabel(row, theme=t, text=account.badge, width=70, corner_radius=8, font=bold_font(t, 13),
                    fg_color=t["alert"] if live else t["ok"], text_color=t["on_alert"] if live else "#000000"
                    ).grid(row=0, column=1, rowspan=2, padx=4)
        ThemedLabel(row, theme=t, text=f"{index + 1:02d} // {account.name}", anchor="w", font=bold_font(t, 14)
                    ).grid(row=0, column=3, sticky="ew", padx=8, pady=(6, 0))
        profile = PROFILES.get(account.profile)
        detail = (f"#{account.login} · {account.server} · {profile.label if profile else account.profile} · "
                  f"DD ≤ {account.max_daily_drawdown_pct:g}% · RISQUE ≤ {account.max_risk_per_trade_pct:g}%")
        ThemedLabel(row, theme=t, text=detail, anchor="w", font=mono_font(10), text_color=t["accent_dim"]
                    ).grid(row=1, column=3, sticky="ew", padx=8, pady=(0, 6))
        ThemedLabel(row, theme=t, text="ACTIF" if account.enabled else "DÉSACTIVÉ", width=84,
                    text_color=t["ok"] if account.enabled else "gray60").grid(row=0, column=4, rowspan=2, padx=6)
        buttons = ctk.CTkFrame(row, fg_color="transparent")
        buttons.grid(row=0, column=5, rowspan=2, padx=(4, 8))
        test_button = ThemedButton(buttons, theme=t, text=TEST_LABEL, width=84, command=lambda a=account: self._test(a))
        test_button.pack(side="left", padx=2)
        self.test_buttons[account.login] = test_button
        ThemedButton(buttons, theme=t, text="▲", width=34, state="disabled" if first else "normal",
                     command=lambda a=account: self._move_up(a)).pack(side="left", padx=2)
        ThemedButton(buttons, theme=t, text="Modifier", width=84, command=lambda a=account: self.edit_account(a)).pack(side="left", padx=2)
        ThemedButton(buttons, theme=t, text="Supprimer", width=84, fg_color=t["alert"], hover_color=t["alert_hover"],
                     text_color=t["on_alert"], command=lambda a=account: self._delete(a)).pack(side="left", padx=2)
        self.rows.append(row)

    # ------------------------------------------------------------------ actions

    def _changed(self) -> None:
        self.refresh()
        self.ctx.on_accounts_changed()

    def _test(self, account: AccountConfig) -> None:
        """TEST MT5 : démarre le terminal isolé en arrière-plan ; le résultat s'affiche dans les logs."""
        if self.ctx.controller.test_terminal(account.login):
            logger.info("[TEST MT5] %s : test lancé (premier démarrage : jusqu'à 90 s), résultat dans Logs", account.name)
        self.sync_test_buttons()

    def sync_test_buttons(self) -> None:
        """Grise les boutons des comptes en cours de test (appelé à chaque tick de l'application, très léger)."""
        running = self.ctx.controller.testing()
        if running == self._testing:
            return
        self._testing = running
        for login, button in self.test_buttons.items():
            busy = login in running
            button.configure(text="TEST…" if busy else TEST_LABEL, state="disabled" if busy else "normal")

    def _toggle(self, account: AccountConfig, var: ctk.BooleanVar) -> None:
        enable = var.get()
        if enable and account.live and not messagebox.askyesno(
                "Compte RÉEL", f"Activer le compte RÉEL « {account.name} » ?\nTout signal reçu passera un ordre réel dessus."):
            var.set(False)
            return
        self.ctx.storage.accounts.set_enabled(account.login, enable)
        logger.info("Compte %s %s", account.name, "activé" if enable else "désactivé")
        self._changed()

    def _move_up(self, account: AccountConfig) -> None:
        order = [a.login for a in self.ctx.storage.accounts.list()]
        index = order.index(account.login)
        if index > 0:
            order[index - 1], order[index] = order[index], order[index - 1]
            self.ctx.storage.accounts.reorder(order)
            self._changed()

    def _delete(self, account: AccountConfig) -> None:
        if messagebox.askyesno("Supprimer", f"Supprimer le compte « {account.name} » (#{account.login}) ?"):
            self.ctx.storage.accounts.delete(account.login)
            self._changed()

    def add_account(self) -> None:
        AccountDialog(self, self.ctx.theme, None, self._save_account, ids=self.ctx.ids)

    def edit_account(self, account: AccountConfig) -> None:
        AccountDialog(self, self.ctx.theme, account, self._save_account, ids=self.ctx.ids)

    def _save_account(self, account: AccountConfig, password: str | None) -> str | None:
        """Retourne un message d'erreur (le dialogue reste ouvert) ou None."""
        try:
            self.ctx.storage.accounts.upsert(account, password=password)
        except AccountValidationError as exc:
            return "Compte refusé : " + " ; ".join(exc.problems)
        except SecretStoreError as exc:
            return f"Mot de passe non enregistré : {exc}"
        logger.info("Compte %s %s enregistré (%s)", account.name, account.badge, account.profile)
        self._changed()
        return None
