"""Écriture ciblée du `.env` de la V2 (réglages modifiés depuis l'interface) : jamais d'importlib.reload."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Mapping

from dotenv import dotenv_values, set_key, unset_key


def format_bool(value: bool) -> str:
    return "true" if value else "false"


def format_list(items: Iterable[str]) -> str | None:
    """Liste -> valeur `.env` séparée par des virgules ; None (clé supprimée) si elle est vide."""
    cleaned = [item.strip() for item in items if item.strip()]
    return ",".join(cleaned) or None


def update_env_file(path: Path | str, updates: Mapping[str, str | None]) -> None:
    """Applique `updates` dans le fichier `.env` (créé au besoin) ; une valeur `None` ou vide supprime la clé.

    Les autres lignes (commentaires, clés inconnues) sont conservées telles quelles.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.touch()
    existing = dotenv_values(target)
    for key, value in updates.items():
        if value is None or value == "":
            if key in existing:  # unset_key journalise un avertissement pour une clé absente
                unset_key(str(target), key, quote_mode="never")
        else:
            set_key(str(target), key, str(value), quote_mode="always")
    if os.name == "nt":  # le fichier contient des identifiants Telegram : lecture réservée à l'utilisateur courant
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
