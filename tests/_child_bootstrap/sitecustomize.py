"""Chargé au démarrage des processus enfants des tests (PYTHONPATH) : rend la racine importable sous le nom `v2`."""
import sys
from pathlib import Path

_root = str(Path(__file__).resolve().parents[2])
sys.path.insert(0, _root)
try:
    import _v2_alias  # noqa: E402,F401
finally:
    sys.path.remove(_root)  # seul le nom `v2` doit être ajouté, pas les modules de premier niveau du dépôt
