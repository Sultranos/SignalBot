"""Réglages > Telegram & Symboles : édition du `.env` V2 (identifiants, canal) et du mapping alias -> symbole broker."""
from __future__ import annotations

import json
from typing import Any

import customtkinter as ctk

from v2.config.envfile import format_list, update_env_file
from v2.config.settings import bounded_int, parse_list
from v2.ui.context import PageContext
from v2.ui.widgets.lcars_widgets import ThemedButton, ThemedLabel, bold_font

FIELDS = (("TELEGRAM_API_ID", "API ID", False), ("TELEGRAM_API_HASH", "API HASH (vide = inchangé)", True),
          ("TELEGRAM_PHONE", "Téléphone (+33...)", False), ("TELEGRAM_CHANNEL_ID", "Canal (ID ou nom)", False))
FILTER_FIELDS = (
    ("ALLOWED_SENDERS", "Traders / Expéditeurs autorisés",
     "Noms, @usernames ou IDs séparés par des virgules (casse ignorée). Vide = tous les expéditeurs du canal."),
    ("IGNORED_KEYWORDS", "Mots-clés ignorés",
     "Séparés par des virgules (ex: RECAP,BILAN,PROMO,ANNULE) : un message qui en contient un est rejeté."),
    ("MAX_SIGNAL_AGE_SEC", "Âge maximum d'un signal (secondes)",
     "Entre 10 et 3600. Un message plus ancien est ignoré. Appliqué immédiatement, sans redémarrage."),
)


class TelegramSection(ctk.CTkFrame):
    def __init__(self, master: Any, ctx: PageContext) -> None:
        super().__init__(master, fg_color="transparent")
        self.ctx, t = ctx, ctx.theme
        settings = ctx.get_settings()
        current = {"TELEGRAM_API_ID": settings.telegram.api_id or "", "TELEGRAM_PHONE": settings.telegram.phone,
                   "TELEGRAM_CHANNEL_ID": settings.telegram.channel}
        ThemedLabel(self, theme=t, text="TELEGRAM", font=bold_font(t, 16), anchor="w").pack(anchor="w", pady=(0, 8))
        self.entries: dict[str, ctk.CTkEntry] = {}
        for key, label, secret in FIELDS:
            line = ctk.CTkFrame(self, fg_color="transparent")
            line.pack(anchor="w", pady=3, fill="x")
            ThemedLabel(line, theme=t, text=label, width=330, anchor="w").pack(side="left")
            entry = ctk.CTkEntry(line, width=300, show="*" if secret else "")
            entry.insert(0, str(current.get(key, "")))
            entry.pack(side="left")
            self.entries[key] = entry
        ThemedLabel(self, theme=t, text="FILTRES DES SIGNAUX", font=bold_font(t, 14), anchor="w").pack(anchor="w", pady=(18, 6))
        filters = settings.filters
        shown = {"ALLOWED_SENDERS": ", ".join(filters.allowed_senders), "IGNORED_KEYWORDS": ", ".join(filters.ignored_keywords),
                 "MAX_SIGNAL_AGE_SEC": str(filters.max_signal_age_s)}
        self.filter_entries: dict[str, ctk.CTkEntry] = {}
        for key, label, help_text in FILTER_FIELDS:
            block = ctk.CTkFrame(self, fg_color="transparent")
            block.pack(anchor="w", pady=3, fill="x")
            line = ctk.CTkFrame(block, fg_color="transparent")
            line.pack(anchor="w")
            ThemedLabel(line, theme=t, text=label, width=330, anchor="w").pack(side="left")
            entry = ctk.CTkEntry(line, width=300)
            entry.insert(0, shown[key])
            entry.pack(side="left")
            ThemedLabel(block, theme=t, text=help_text, anchor="w", justify="left", wraplength=640,
                        text_color=t["accent_dim"]).pack(anchor="w")
            self.filter_entries[key] = entry
        ThemedLabel(self, theme=t, text="MAPPING DES SYMBOLES (alias du message → symbole du courtier)", font=bold_font(t, 14),
                    anchor="w").pack(anchor="w", pady=(18, 6))
        self.rows_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.rows_frame.pack(anchor="w")
        self.symbol_rows: list[tuple[ctk.CTkFrame, ctk.CTkEntry, ctk.CTkEntry]] = []
        for alias, broker in settings.symbol_overrides.items():
            self.add_row(alias, broker)
        actions = ctk.CTkFrame(self, fg_color="transparent")
        actions.pack(anchor="w", pady=12)
        ThemedButton(actions, theme=t, ids=ctx.ids, text="Ajouter un symbole", width=210, command=self.add_row).pack(side="left")
        ThemedButton(actions, theme=t, ids=ctx.ids, text="Sauvegarder", width=170, command=self.save).pack(side="left", padx=8)
        self.message = ThemedLabel(self, theme=t, text="", anchor="w", wraplength=640)
        self.message.pack(anchor="w")

    def add_row(self, alias: str = "", broker: str = "") -> None:
        frame = ctk.CTkFrame(self.rows_frame, fg_color="transparent")
        frame.pack(anchor="w", pady=2)
        alias_entry, broker_entry = ctk.CTkEntry(frame, width=170, placeholder_text="alias (ex: GOLD)"), ctk.CTkEntry(frame, width=200, placeholder_text="symbole broker (ex: XAUUSD.m)")
        alias_entry.insert(0, alias)
        broker_entry.insert(0, broker)
        alias_entry.pack(side="left")
        ThemedLabel(frame, theme=self.ctx.theme, text="→", width=30).pack(side="left")
        broker_entry.pack(side="left")
        row = (frame, alias_entry, broker_entry)
        ctk.CTkButton(frame, text="✕", width=30, command=lambda r=row: self._remove(r)).pack(side="left", padx=6)
        self.symbol_rows.append(row)

    def _remove(self, row: tuple[ctk.CTkFrame, ctk.CTkEntry, ctk.CTkEntry]) -> None:
        row[0].destroy()
        self.symbol_rows.remove(row)

    def save(self) -> None:
        t = self.ctx.theme
        mapping: dict[str, str] = {}
        for _frame, alias, broker in self.symbol_rows:
            a, b = alias.get().strip(), broker.get().strip()
            if not a and not b:
                continue
            if not a or not b:
                self.message.configure(text="Mapping : alias et symbole broker sont tous deux requis", text_color=t["alert"])
                return
            mapping[a] = b
        values: dict[str, str | None] = {k: e.get().strip() for k, e in self.entries.items()}
        try:
            age = bounded_int(10, 3600)(self.filter_entries["MAX_SIGNAL_AGE_SEC"].get().strip())
        except ValueError:
            self.message.configure(text="Âge maximum invalide : entier de 10 à 3600 secondes", text_color=t["alert"])
            return
        values["ALLOWED_SENDERS"] = format_list(parse_list(self.filter_entries["ALLOWED_SENDERS"].get()))
        values["IGNORED_KEYWORDS"] = format_list(parse_list(self.filter_entries["IGNORED_KEYWORDS"].get()))
        values["MAX_SIGNAL_AGE_SEC"] = str(age)
        if not values["TELEGRAM_API_HASH"]:
            del values["TELEGRAM_API_HASH"]  # vide : on conserve le hash existant
        values["SYMBOL_MAP_JSON"] = json.dumps(mapping, ensure_ascii=False) if mapping else None
        try:
            update_env_file(self.ctx.paths.env_file, values)
        except OSError as exc:
            self.message.configure(text=f"Écriture impossible : {exc}", text_color=t["alert"])
            return
        error = self.ctx.reload_settings()
        text = error or "Paramètres sauvegardés. Relancez l'écoute (PAUSE puis START) pour les identifiants Telegram."
        self.message.configure(text=text, text_color=t["alert"] if error else t["ok"])
