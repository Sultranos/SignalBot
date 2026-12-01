"""Garde-fous d'architecture : pureté de core/, sens des dépendances et taille des fichiers."""
import ast
import subprocess
import sys
import unittest
from pathlib import Path

V2 = Path(__file__).resolve().parents[2]
MAX_LINES = 400
GUI_AND_BROKER_LIBS = {"MetaTrader5", "tkinter", "customtkinter", "matplotlib"}
IGNORED_DIRS = {"build", "dist", "data", "logs", "mt5_instances", ".venv", "venv", ".git"}


def imports_of(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    return names


def python_files(*parts: str) -> list[Path]:
    found = (V2.joinpath(*parts) if parts else V2).rglob("*.py")
    return sorted(p for p in found if not IGNORED_DIRS.intersection(p.relative_to(V2).parts))


class ArchitectureTests(unittest.TestCase):
    def assert_no_import(self, files, forbidden_prefixes):
        for path in files:
            for name in imports_of(path):
                for prefix in forbidden_prefixes:
                    self.assertFalse(
                        name == prefix or name.startswith(prefix + "."),
                        f"{path.relative_to(V2)} importe {name} (interdit)",
                    )

    def test_core_is_pure_python(self):
        self.assert_no_import(python_files("core"), GUI_AND_BROKER_LIBS | {"sqlite3"})

    def test_core_does_not_depend_on_outer_layers(self):
        self.assert_no_import(
            python_files("core"),
            {"v2.storage", "v2.config", "v2.ui", "v2.market", "v2.observability", "v2.brokers.mt5", "v2.signals", "v2.app"},
        )

    def test_config_storage_and_signals_never_touch_mt5_or_gui(self):
        for layer in ("config", "storage", "signals", "market", "observability", "brokers"):
            allowed = {"MetaTrader5"} if layer == "brokers" else set()  # seul brokers/mt5 parle MetaTrader5 (par nom de module)
            self.assert_no_import(python_files(layer), GUI_AND_BROKER_LIBS - allowed)

    def test_metatrader_is_never_imported_at_module_level_anywhere(self):
        """MetaTrader5 est chargé par nom dans les workers : ni l'interface ni le moteur ne l'importent."""
        self.assert_no_import([p for p in python_files() if "tests" not in p.parts], {"MetaTrader5"})

    def test_broker_interface_is_pure(self):
        self.assert_no_import([V2 / "brokers" / "base.py"], GUI_AND_BROKER_LIBS)

    def test_ui_only_depends_on_the_event_bus_and_pure_layers(self):
        ui = sorted((V2 / "ui").rglob("*.py"))
        self.assertTrue(ui)
        self.assert_no_import(ui, {
            "MetaTrader5", "v2.brokers", "v2.core.engine", "v2.core.pipeline", "v2.core.maintenance",
            "v2.runtime", "v2.app", "v2.signals.telegram_source", "v2.market.yahoo", "telethon",
        })

    def test_importing_the_ui_never_loads_metatrader_the_engine_or_the_runtime(self):
        modules = [".".join(("v2", *p.relative_to(V2).with_suffix("").parts)).removesuffix(".__init__") for p in python_files("ui")]
        bootstrap = "" if V2.name == "v2" else f"sys.path.insert(0, {str(V2)!r})\nimport _v2_alias\n"
        code = ("import importlib, sys\n" + bootstrap +
                f"for name in {modules!r}:\n    importlib.import_module(name)\n"
                "forbidden = ('MetaTrader5', 'telethon', 'v2.runtime', 'v2.app', 'v2.core.engine', 'v2.core.pipeline', 'v2.brokers.mt5')\n"
                "print(sorted(m for m in forbidden if m in sys.modules))\n")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=V2.parent, timeout=180)
        self.assertEqual(out.stdout.strip(), "[]", out.stderr[-600:])

    def test_no_v1_module_is_imported(self):
        v1_modules = {"main", "app_gui", "executor", "risk_manager", "signal_parser", "position_tracker",
                      "trade_history", "gui_themes", "account_worker", "mt5_connect", "wizard_gui", "updater", "telegram_listener"}
        for path in python_files():
            for name in imports_of(path):
                self.assertNotIn(name.split(".")[0], v1_modules, f"{path.relative_to(V2)} importe le module V1 {name}")

    def test_files_stay_small(self):
        for path in python_files():
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, MAX_LINES, f"{path.relative_to(V2)} : {lines} lignes (max {MAX_LINES})")

    def test_every_package_has_an_init(self):
        for directory in {p.parent for p in python_files() if "__pycache__" not in p.parts}:
            self.assertTrue((directory / "__init__.py").exists(), f"{directory.relative_to(V2)} sans __init__.py")


if __name__ == "__main__":
    unittest.main()
