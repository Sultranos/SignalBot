"""Test package.

Les chemins d'échec testés journalisent volontairement des erreurs : sans handler, le « last resort » de logging les
afficherait sur stderr et noierait la sortie de la suite. `assertLogs` reste fonctionnel (il installe son propre handler).
"""
import logging
import os
from pathlib import Path

try:  # dépôt autonome (racine non nommée `v2`) : les tests et leurs processus enfants importent `v2.*`
    import _v2_alias  # noqa: F401
except ImportError:
    pass
else:
    _boot = str(Path(__file__).resolve().parent / "_child_bootstrap")
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [_boot, os.environ.get("PYTHONPATH")]))

logging.getLogger("v2").addHandler(logging.NullHandler())
