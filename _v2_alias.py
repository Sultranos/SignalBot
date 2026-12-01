"""Rend ce dossier importable sous le nom `v2` quand il est la racine d'un dépôt autonome (dossier nommé autrement)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def install() -> None:
    if importlib.util.find_spec("v2") is not None:
        return
    spec = importlib.util.spec_from_file_location("v2", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    if spec is None or spec.loader is None:
        raise ImportError(f"{ROOT} n'est pas un paquet importable")
    module = importlib.util.module_from_spec(spec)
    sys.modules["v2"] = module
    spec.loader.exec_module(module)


install()
