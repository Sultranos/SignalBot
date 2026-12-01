"""Dialogues : édition d'un compte (badge LIVE/DEMO explicite), fermeture de l'application, saisie/confirmation."""
from __future__ import annotations

import tkinter
from typing import Any, Callable

import customtkinter as ctk

from v2.config.profiles import PROFILES, default_profile, get_profile
from v2.core.models import AccountConfig
from v2.ui.controllers import PromptRequest
from v2.ui.theme import Theme
from v2.ui.widgets.lcars_widgets import MatrixIds, ThemedButton, ThemedLabel, bold_font


class _Dialog(ctk.CTkToplevel):
    def __init__(self, master: Any, theme: Theme, title: str, size: str) -> None:
        super().__init__(master)
        self.theme = theme
        self.title(title)
        self.geometry(size)
        self.resizable(False, False)
        self.after(150, self._focus)

    def _focus(self) -> None:
        try:
            if not self.winfo_exists():
                return
            self.grab_set()
        except tkinter.TclError:
            return  # fenêtre détruite ou non visible : le dialogue reste utilisable sans grab
        self.focus()


class AccountDialog(_Dialog):
    """Ajout / modification d'un compte. `on_save(account, password)` retourne un message d'erreur ou None."""

    def __init__(self, master: Any, theme: Theme, account: AccountConfig | None,
                 on_save: Callable[[AccountConfig, str | None], str | None], ids: MatrixIds | None = None) -> None:
        super().__init__(master, theme, "Modifier le compte" if account else "Ajouter un compte", "460x640")
        self._editing, self._on_save, self._ids = account, on_save, ids
        live = account.live if account else False
        profile = account.profile if account else default_profile(live)
        self.entries: dict[str, ctk.CTkEntry] = {}
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=18, pady=(14, 4))
        body.grid_columnconfigure(1, weight=1)
        rows = [("name", "Nom", account.name if account else ""), ("login", "Login MT5", str(account.login) if account else ""),
                ("server", "Serveur", account.server if account else ""),
                ("password", "Mot de passe" + (" (vide = inchangé)" if account else ""), ""),
                ("terminal_path", "Terminal modèle (optionnel)", (account.terminal_path or "") if account else ""),
                ("dd", "Drawdown journalier max (%)", str(account.max_daily_drawdown_pct) if account else ""),
                ("risk", "Risque max par trade (%)", str(account.max_risk_per_trade_pct) if account else ""),
                ("magic", "Magic number", str(account.magic_number) if account else "123456")]
        for r, (key, label, value) in enumerate(rows):
            ThemedLabel(body, theme=theme, text=label, anchor="w").grid(row=r, column=0, sticky="w", pady=4)
            entry = ctk.CTkEntry(body, width=240, show="*" if key == "password" else "")
            entry.grid(row=r, column=1, sticky="ew", padx=(10, 0), pady=4)
            entry.insert(0, value)
            if key == "login" and account:
                entry.configure(state="disabled")  # le login identifie le compte : non modifiable
            self.entries[key] = entry
        n = len(rows)
        ThemedLabel(body, theme=theme, text="Profil de risque", anchor="w").grid(row=n, column=0, sticky="w", pady=4)
        self.profile_var = ctk.StringVar(value=profile)
        ctk.CTkOptionMenu(body, values=list(PROFILES), variable=self.profile_var, command=self._profile_changed,
                          width=240).grid(row=n, column=1, sticky="ew", padx=(10, 0), pady=4)
        ThemedLabel(body, theme=theme, text="Compte RÉEL (live)", anchor="w").grid(row=n + 1, column=0, sticky="w", pady=4)
        self.live_var = ctk.BooleanVar(value=live)
        ctk.CTkSwitch(body, text="", variable=self.live_var, command=self._live_changed).grid(
            row=n + 1, column=1, sticky="w", padx=(10, 0))
        self.badge = ThemedLabel(body, theme=theme, text="", font=bold_font(theme, 13), corner_radius=8, width=90)
        self.badge.grid(row=n + 2, column=1, sticky="w", padx=(10, 0), pady=2)
        ThemedLabel(body, theme=theme, text="Activé", anchor="w").grid(row=n + 3, column=0, sticky="w", pady=4)
        self.enabled_var = ctk.BooleanVar(value=account.enabled if account else False)
        ctk.CTkSwitch(body, text="", variable=self.enabled_var).grid(row=n + 3, column=1, sticky="w", padx=(10, 0))
        self.error = ThemedLabel(self, theme=theme, text="", text_color=theme["alert"], wraplength=420)
        self.error.pack(padx=18, pady=2)
        actions = ctk.CTkFrame(self, fg_color="transparent")
        actions.pack(pady=(4, 14))
        ThemedButton(actions, theme=theme, ids=ids, text="Enregistrer", width=150, command=self._save).pack(side="left", padx=6)
        ThemedButton(actions, theme=theme, text="Annuler", width=120, command=self.destroy).pack(side="left", padx=6)
        self._refresh_badge()
        if not account:
            self._profile_changed(profile)

    def _live_changed(self) -> None:
        self.profile_var.set(default_profile(self.live_var.get(), self.entries["server"].get()))
        self._profile_changed(self.profile_var.get())

    def _profile_changed(self, name: str) -> None:
        """Plafonds du profil proposés par défaut (modifiables à la baisse)."""
        try:
            profile = get_profile(name)
        except ValueError:
            return
        for key, value in (("dd", profile.max_daily_drawdown_pct), ("risk", profile.max_risk_per_trade_pct)):
            entry = self.entries[key]
            entry.delete(0, "end")
            entry.insert(0, str(value))
        self._refresh_badge()

    def _refresh_badge(self) -> None:
        t, live = self.theme, self.live_var.get()
        self.badge.configure(text="[LIVE]" if live else "[DEMO]", fg_color=t["alert"] if live else t["ok"],
                             text_color=t["on_alert"] if live else "#000000")

    def _save(self) -> None:
        self._refresh_badge()
        raw = {k: e.get().strip() for k, e in self.entries.items()}
        login = self._editing.login if self._editing else raw["login"]
        try:
            account = AccountConfig.from_mapping({
                "login": login, "name": raw["name"] or login, "server": raw["server"], "live": self.live_var.get(),
                "profile": self.profile_var.get(), "max_daily_drawdown_pct": raw["dd"], "max_risk_per_trade_pct": raw["risk"],
                "magic_number": raw["magic"] or 123456, "enabled": self.enabled_var.get(),
                "terminal_path": raw["terminal_path"] or None,
            })
        except ValueError as exc:
            self.error.configure(text=str(exc))
            return
        message = self._on_save(account, raw["password"] or None)
        if message:
            self.error.configure(text=message)
        else:
            self.destroy()


class CloseDialog(_Dialog):
    """Croix de la fenêtre : réduire, quitter ou annuler."""

    def __init__(self, master: Any, theme: Theme, running: bool, on_minimize: Callable[[], None],
                 on_quit: Callable[[], None]) -> None:
        super().__init__(master, theme, "Fermer SignalBot", "440x290")
        self._minimize, self._quit = on_minimize, on_quit
        text = ("Le bot écoute encore Telegram : quitter l'arrête.\n(Les trades suivis restent protégés par leurs SL/TP côté courtier.)"
                if running else "Que souhaitez-vous faire ?")
        ThemedLabel(self, theme=theme, text=text, wraplength=380, font=bold_font(theme, 14)).pack(padx=24, pady=(24, 14))
        ThemedButton(self, theme=theme, text="Réduire dans la barre des tâches", height=36, command=self._do_minimize).pack(fill="x", padx=32, pady=4)
        ThemedButton(self, theme=theme, text="Quitter l'application", height=36, fg_color=theme["alert"],
                     hover_color=theme["alert_hover"], border_color=theme["alert"], text_color=theme["on_alert"],
                     command=self._do_quit).pack(fill="x", padx=32, pady=4)
        ThemedButton(self, theme=theme, text="Annuler", height=36, command=self.destroy).pack(fill="x", padx=32, pady=4)

    def _do_minimize(self) -> None:
        self.destroy()
        self._minimize()

    def _do_quit(self) -> None:
        self.destroy()
        self._quit()


class PromptDialog(_Dialog):
    """Réponse à une `PromptRequest` : saisie (code Telegram, 2FA masqué) ou confirmation oui/non."""

    def __init__(self, master: Any, theme: Theme, request: PromptRequest) -> None:
        super().__init__(master, theme, request.title, "420x230")
        self._request, self._answered = request, False
        ThemedLabel(self, theme=theme, text=request.text, wraplength=370).pack(padx=24, pady=(20, 10))
        self._entry: ctk.CTkEntry | None = None
        if request.kind == "ask":
            self._entry = ctk.CTkEntry(self, width=300, show="*" if request.secret else "")
            self._entry.pack(pady=6)
            self._entry.bind("<Return>", lambda _e: self._ok())
        actions = ctk.CTkFrame(self, fg_color="transparent")
        actions.pack(pady=14)
        ThemedButton(actions, theme=theme, text="Oui" if request.kind == "confirm" else "Valider", width=120,
                     command=self._ok).pack(side="left", padx=6)
        ThemedButton(actions, theme=theme, text="Non" if request.kind == "confirm" else "Annuler", width=120,
                     command=self._cancel).pack(side="left", padx=6)
        self.protocol("WM_DELETE_WINDOW", self._cancel)

    def _finish(self, value: Any) -> None:
        if not self._answered:
            self._answered = True
            self._request.respond(value)
        self.destroy()

    def _ok(self) -> None:
        self._finish(self._entry.get() if self._entry else True)

    def _cancel(self) -> None:
        self._finish(None if self._entry else False)
