"""Contrat avec le vrai module `MetaTrader5` : le faux module des tests ne doit jamais dériver de la réalité.

Seul l'import du module est utilisé (aucune connexion à un terminal) ; les tests sont ignorés si le paquet est absent.
"""
import ast
import unittest
from pathlib import Path

from v2.tests.fake_mt5 import FakeMt5

try:
    import MetaTrader5 as real_mt5
except ImportError:  # pragma: no cover
    real_mt5 = None

V2 = Path(__file__).resolve().parents[2]
CONSTANTS = [name for name in vars(FakeMt5) if name.isupper()]


def mt5_names_used_by_the_mt5_layer() -> set[str]:
    """Noms `mt5.XXX` réellement utilisés par brokers/mt5 (analyse statique du code)."""
    names: set[str] = set()
    for path in (V2 / "brokers" / "mt5").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute) and node.value.attr in ("_mt5",) and node.value.value.__class__ is ast.Name:
                names.add(node.attr)
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "mt5":
                names.add(node.attr)
    return names


@unittest.skipIf(real_mt5 is None, "MetaTrader5 non installé")
class RealModuleContractTests(unittest.TestCase):
    def test_every_name_used_by_the_mt5_layer_exists_in_the_real_module(self):
        used = mt5_names_used_by_the_mt5_layer()
        self.assertGreater(len(used), 20)  # garde-fou : l'analyse statique trouve bien les appels
        missing = sorted(name for name in used if not hasattr(real_mt5, name))
        self.assertEqual(missing, [], "noms inconnus de MetaTrader5")

    def test_fake_constants_have_the_real_values(self):
        for name in CONSTANTS:
            self.assertTrue(hasattr(real_mt5, name), name)
            self.assertEqual(getattr(FakeMt5, name), getattr(real_mt5, name), name)

    def test_fake_exposes_every_function_the_mt5_layer_calls(self):
        used = mt5_names_used_by_the_mt5_layer()
        functions = {n for n in used if not n.isupper()}
        missing = sorted(n for n in functions if not hasattr(FakeMt5, n))
        self.assertEqual(missing, [], "fonctions utilisées mais absentes du faux module")

    def test_the_rate_array_layout_matches_the_real_one(self):
        """Le code lit `rates[0]["time"]` : même accès que sur les tableaux structurés réels de MT5."""
        rates = FakeMt5().copy_rates_from_pos("XAUUSD", FakeMt5.TIMEFRAME_M1, 0, 1)
        self.assertEqual(int(rates[0]["time"]), FakeMt5().server_time - 60)


if __name__ == "__main__":
    unittest.main()
