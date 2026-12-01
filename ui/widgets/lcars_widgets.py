"""Widgets LCARS : libellés et boutons thémés (formes pill/flatside, identifiants matriciels Picard, glow au survol)."""
from __future__ import annotations

from typing import Any

import customtkinter as ctk

from v2.ui.theme import Theme

# Rayons PICARD par forme : lcars-pill-button, flatside-button, lcars-button.
PICARD_RADIUS = {"pill": 20, "flatside": 2, "standard": 6}


class MatrixIds:
    """Générateur des identifiants matriciels 47-NN des boutons PICARD (01-04 réservés à la navigation)."""

    def __init__(self, start: int = 5) -> None:
        self._start = start
        self._next = start

    def next(self) -> str:
        ident = f"47-{self._next % 100:02d}"
        self._next += 1
        return ident

    def reset(self) -> None:
        self._next = self._start


class ThemedLabel(ctk.CTkLabel):
    """Libellé forcé en MAJUSCULES sous LCARS."""

    def __init__(self, master: Any, *, theme: Theme, **kwargs: Any) -> None:
        self._theme = theme
        if theme.lcars and "text" in kwargs:
            kwargs["text"] = str(kwargs["text"]).upper()
        super().__init__(master, **kwargs)

    def configure(self, require_redraw: bool = False, **kwargs: Any) -> None:
        if self._theme.lcars and "text" in kwargs:
            kwargs["text"] = str(kwargs["text"]).upper()
        super().configure(require_redraw=require_redraw, **kwargs)


class ThemedButton(ctk.CTkButton):
    """Bouton LCARS : majuscules et gras ; sous PICARD, forme au choix, identifiant matriciel et survol bright-blue."""

    def __init__(self, master: Any, *, theme: Theme, kind: str = "standard", ids: MatrixIds | None = None,
                 **kwargs: Any) -> None:
        self._theme = theme
        self._glow_saved: tuple[Any, Any] | None = None
        self._matrix_id: str | None = None
        alert = kwargs.get("fg_color") == theme["alert"]
        if theme.lcars:
            if "text" in kwargs:
                kwargs["text"] = str(kwargs["text"]).upper()
            kwargs.setdefault("font", ctk.CTkFont(family=theme.font, size=13, weight="bold"))
        if theme.picard:
            kwargs.setdefault("corner_radius", PICARD_RADIUS.get(kind, 6))
            # flatside : la bordure latérale est un liseré séparé (CTk n'a pas de bordure par côté).
            kwargs.setdefault("border_width", 0 if kind == "flatside" else theme["border"])
            kwargs.setdefault("border_color", theme["alert"] if alert else theme["btn_border"])
            if not alert:
                kwargs["hover_color"] = theme["bright_blue"]
            text = str(kwargs.get("text", ""))
            # Les boutons étroits (icônes, lignes de liste) gardent leur libellé court.
            if ids is not None and text and "//" not in text and kwargs.get("width", 140) >= 100:
                self._matrix_id = ids.next()
                kwargs["text"] = f"{self._matrix_id} // {text}"
        super().__init__(master, **kwargs)
        if theme.picard and not alert:
            self.bind("<Enter>", self._glow_on, add=True)
            self.bind("<Leave>", self._glow_off, add=True)

    def _glow_on(self, _event: Any = None) -> None:
        if str(self.cget("state")) == "disabled":
            return
        self._glow_saved = (self.cget("border_color"), self.cget("text_color"))
        super().configure(border_color=self._theme["bright_blue"], text_color=self._theme["btn_hover_text"])

    def _glow_off(self, _event: Any = None) -> None:
        if self._glow_saved is not None:
            border, text = self._glow_saved
            self._glow_saved = None
            super().configure(border_color=border, text_color=text)

    def configure(self, require_redraw: bool = False, **kwargs: Any) -> None:
        if self._theme.lcars and "text" in kwargs:
            kwargs["text"] = str(kwargs["text"]).upper()
            if self._matrix_id and "//" not in kwargs["text"]:
                kwargs["text"] = f"{self._matrix_id} // {kwargs['text']}"
        super().configure(require_redraw=require_redraw, **kwargs)


def mono_font(size: int = 11, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family="Consolas", size=size, weight=weight)  # type: ignore[arg-type]


def bold_font(theme: Theme, size: int = 13) -> ctk.CTkFont:
    return ctk.CTkFont(family=theme.font, size=size, weight="bold")
