"""Thèmes LCARS Picard (défaut), LCARS Official et Cyberpunk, avec personnalisation des couleurs (custom_themes.json).

`Theme` est immuable : aucune constante globale mutable. Les widgets reçoivent le thème en paramètre.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

logger = logging.getLogger(__name__)

THEME_LABELS = {"PICARD": "LCARS PICARD", "LCARS": "LCARS OFFICIAL", "CYBERPUNK": "CYBERPUNK 2077"}
DEFAULT_THEME = "PICARD"
LCARS_STYLES = frozenset({"LCARS", "PICARD"})  # structure LCARS : arceau, capsules, majuscules

# Couleurs modifiables depuis l'interface : (clé de palette, libellé).
EDITABLE_KEYS: tuple[tuple[str, str], ...] = (
    ("accent", "Couleur principale (accent)"), ("btn", "Couleur secondaire (boutons)"),
    ("alert", "Couleur d'alerte"), ("ok", "Couleur de validation (OK)"), ("bg", "Couleur de fond"),
)

PALETTES: Mapping[str, Mapping[str, Any]] = {
    "CYBERPUNK": {
        "bg": "#000000", "panel": "#121212", "accent": "#fcee0a", "accent_hover": "#fff56a",
        "accent_dim": "#5b989c", "text": "#57A3AD", "alert": "#ff0055", "alert_hover": "#b3003c",
        "ok": "#00f0ff", "warn": "#fcee0a", "btn": "#1c1c1c", "btn_hover": "#2e2e2e",
        "btn_text": "#00f0ff", "input": "#0a0a0a", "textbox": "#0a0a0a", "grid": "#2a2a2a",
        "nav_active": "#fcee0a", "on_accent": "#000000", "on_alert": "#ffffff",
        "radius": 0, "btn_radius": 0, "border": 1, "font": "Roboto",
        "logs": {"DEBUG": "#5f7f86", "INFO": "#b8f7ff", "WARNING": "#fcee0a", "ERROR": "#ff4d88", "CRITICAL": "#ff0055"},
    },
    "PICARD": {
        "bg": "#000000", "panel": "#050914", "accent": "#37a6d1", "accent_hover": "#80e5ff",
        "accent_dim": "#52596e", "text": "#91cbe4", "alert": "#e7442a", "alert_hover": "#ff6753",
        "ok": "#00ffaa", "warn": "#ffaa00", "btn": "#0c1424", "btn_hover": "#162842",
        "btn_border": "#37a6d1", "btn_hover_text": "#ffffff", "bright_blue": "#41c4f7",
        "btn_text": "#1e87b1", "input": "#0a0f1a", "textbox": "#000000", "grid": "#1d2a45",
        "nav_active": "#37a6d1", "on_accent": "#000000", "on_alert": "#000000",
        "radius": 10, "btn_radius": 18, "border": 2, "font": "Antonio",
        "font_fallbacks": ("Trebuchet MS", "Arial Narrow"),
        "logs": {"DEBUG": "#52596e", "INFO": "#91cbe4", "WARNING": "#ffaa00", "ERROR": "#ff6753", "CRITICAL": "#e7442a"},
    },
    "LCARS": {
        "bg": "#000000", "panel": "#000000", "accent": "#ff9900", "accent_hover": "#ffb347",
        "accent_dim": "#4cecaa", "text": "#ffcc66", "alert": "#cc0000", "alert_hover": "#990000",
        "ok": "#99ccff", "warn": "#ffcc66", "btn": "#cc99ff", "btn_hover": "#ddb8ff",
        "btn_text": "#000000", "input": "#000000", "textbox": "#000000", "grid": "#33220a",
        "nav_active": "#ff9900", "on_accent": "#000000", "on_alert": "#ffffff",
        "radius": 20, "btn_radius": 16, "border": 2, "font": "Trebuchet MS",
        "logs": {"DEBUG": "#997744", "INFO": "#ffcc66", "WARNING": "#ff9900", "ERROR": "#ff3333", "CRITICAL": "#ff3333"},
    },
}

_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def is_valid_hex(value: str) -> bool:
    return isinstance(value, str) and bool(_HEX_RE.match(value))


def shade(color: str, factor: float) -> str:
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return "#{:02x}{:02x}{:02x}".format(*(min(255, int(v * factor)) for v in (r, g, b)))


def text_on(color: str) -> str:
    """Noir ou blanc selon la luminance du fond, pour garder le texte lisible."""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return "#000000" if 0.299 * r + 0.587 * g + 0.114 * b > 140 else "#ffffff"


@dataclass(frozen=True)
class Theme:
    name: str
    colors: Mapping[str, Any]
    font: str

    def __getitem__(self, key: str) -> Any:
        return self.colors[key]

    @property
    def lcars(self) -> bool:
        return self.name in LCARS_STYLES

    @property
    def picard(self) -> bool:
        return self.name == "PICARD"

    @property
    def log_colors(self) -> Mapping[str, str]:
        return self.colors["logs"]

    def status_style(self, alerting: bool, level: str = "") -> dict[str, str]:
        """Texte et couleurs du bandeau 02-ALERT (alerte ou nominal)."""
        if alerting:
            return {"text": f"RED ALERT // {level or 'CRITICAL'} LOG", "fg_color": self["alert"], "text_color": self["on_alert"]}
        if self.picard:
            return {"text": "SYS-ONLINE", "fg_color": self["btn"], "text_color": self["text"]}
        return {"text": "SYS-ONLINE", "fg_color": self["ok"], "text_color": text_on(self["ok"])}


def merge_palette(name: str, custom: Mapping[str, str]) -> dict[str, Any]:
    """Palette officielle fusionnée avec les couleurs personnalisées ; les teintes dérivées suivent."""
    base = PALETTES[name]
    p = dict(base)
    p["logs"] = dict(base["logs"])
    p.setdefault("btn_border", base["accent"])
    p.setdefault("btn_hover_text", base["accent_hover"])
    p.setdefault("bright_blue", base["accent_hover"])
    p.update(custom)
    if "accent" in custom:
        p["accent_hover"] = shade(custom["accent"], 1.25)
        if base["nav_active"] == base["accent"]:
            p["nav_active"] = custom["accent"]
        if p["btn_border"] == base["accent"]:
            p["btn_border"] = custom["accent"]
        if p["btn_hover_text"] == base["accent_hover"]:
            p["btn_hover_text"] = p["accent_hover"]
    if "btn" in custom:
        p["btn_hover"] = shade(custom["btn"], 1.2)
    if "alert" in custom:
        p["alert_hover"] = shade(custom["alert"], 0.7)
    if "bg" in custom:
        for key in ("panel", "input", "textbox"):
            if base[key] == base["bg"]:
                p[key] = custom["bg"]
    return p


def resolve_font(palette: Mapping[str, Any], installed: set[str] | None) -> str:
    """Première police disponible parmi la police du thème et ses replis."""
    fallbacks = palette.get("font_fallbacks", ())
    if not fallbacks or installed is None:
        return palette["font"]
    return next((f for f in (palette["font"], *fallbacks) if f.lower() in installed), fallbacks[0])


class ThemeStore:
    """Couleurs personnalisées dans `custom_themes.json` (un fichier invalide est ignoré, jamais bloquant)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, dict[str, str]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.error("%s illisible (%s) : personnalisations ignorées", self.path.name, exc)
            return {}
        if not isinstance(raw, dict):
            return {}
        allowed = {key for key, _ in EDITABLE_KEYS}
        return {str(n).upper(): {k: v.lower() for k, v in c.items() if k in allowed and is_valid_hex(v)}
                for n, c in raw.items() if isinstance(c, dict)}

    def save(self, name: str, colors: Mapping[str, str]) -> None:
        """Enregistre les couleurs du thème ; ValueError si une valeur n'est pas un hexadécimal #rrggbb."""
        clean = {k: v.lower() for k, v in colors.items() if k in dict(EDITABLE_KEYS)}
        bad = [k for k, v in clean.items() if not is_valid_hex(v)]
        if bad:
            raise ValueError(f"Couleur hexadécimale invalide : {', '.join(bad)}")
        data = self.load()
        data[name.upper()] = clean
        self._write(data)

    def reset(self, name: str) -> None:
        data = self.load()
        if data.pop(name.upper(), None) is not None:
            self._write(data)

    def build(self, name: str, installed_fonts: Callable[[], set[str]] | None = None) -> Theme:
        name = name.strip().upper()
        if name not in PALETTES:
            name = DEFAULT_THEME
        palette = merge_palette(name, self.load().get(name, {}))
        installed = installed_fonts() if installed_fonts and palette.get("font_fallbacks") else None
        return Theme(name, palette, resolve_font(palette, installed))

    def _write(self, data: dict[str, dict[str, str]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)


def apply_to_ctk(theme: Theme) -> None:
    """Applique le thème aux valeurs par défaut de CustomTkinter (à appeler avant de créer les widgets)."""
    import customtkinter as ctk

    p, name = theme.colors, theme.name
    ctk.set_appearance_mode("Dark")
    ctk.set_default_color_theme("blue")  # recharge la base : écrase les surcharges du thème précédent

    def c(color: str) -> list[str]:
        return [color, color]

    border = p["border"]
    overrides: dict[str, dict[str, Any]] = {
        "CTk": {"fg_color": c(p["bg"])}, "CTkToplevel": {"fg_color": c(p["bg"])},
        "CTkFrame": {"fg_color": c(p["panel"]), "top_fg_color": c(p["panel"]), "border_color": c(p["accent_dim"]),
                     "corner_radius": p["radius"]},
        "CTkButton": {"fg_color": c(p["btn"]), "hover_color": c(p["btn_hover"]), "border_color": c(p["btn_border"]),
                      "text_color": c(p["btn_text"]), "text_color_disabled": c("#666666"),
                      "border_width": border if name == "PICARD" else (0 if theme.lcars else border),
                      "corner_radius": p["btn_radius"]},
        "CTkLabel": {"text_color": c(p["text"])},
        "CTkEntry": {"fg_color": c(p["input"]), "border_color": c(p["accent_dim"]), "text_color": c(p["text"]),
                     "placeholder_text_color": c("#777777"), "border_width": max(border, 1),
                     "corner_radius": min(p["btn_radius"], 14)},
        "CTkSwitch": {"fg_color": c("#262626"), "progress_color": c(p["ok"]), "button_color": c(p["accent"]),
                      "button_hover_color": c(p["accent_hover"]), "text_color": c(p["text"])},
        "CTkRadioButton": {"fg_color": c(p["accent"]), "hover_color": c(p["accent_hover"]),
                           "border_color": c(p["accent_dim"]), "text_color": c(p["text"])},
        "CTkOptionMenu": {"fg_color": c(p["btn"]), "button_color": c(p["accent_dim"]),
                          "button_hover_color": c(p["accent"]), "text_color": c(p["btn_text"]),
                          "corner_radius": p["btn_radius"]},
        "CTkTextbox": {"fg_color": c(p["textbox"]), "border_color": c(p["accent_dim"]), "border_width": max(border, 1),
                       "text_color": c(p["text"]), "scrollbar_button_color": c(p["accent_dim"]),
                       "scrollbar_button_hover_color": c(p["accent"]), "corner_radius": min(p["radius"], 14)},
        "CTkScrollbar": {"button_color": c(p["accent_dim"]), "button_hover_color": c(p["accent"])},
        "CTkScrollableFrame": {"label_fg_color": c(p["panel"])},
    }
    for widget, props in overrides.items():
        ctk.ThemeManager.theme.setdefault(widget, {}).update(props)
    ctk.ThemeManager.theme.setdefault("CTkFont", {})["family"] = theme.font


def installed_font_families() -> set[str]:
    """Polices installées (minuscules) ; ensemble vide si Tk est inutilisable."""
    import tkinter
    import tkinter.font as tkfont

    created = None
    try:
        root = getattr(tkinter, "_default_root", None)
        if root is None:
            root = created = tkinter.Tk()
            root.withdraw()
        return {f.lower() for f in tkfont.families(root)}
    except tkinter.TclError:
        return set()
    finally:
        if created is not None:
            created.destroy()
