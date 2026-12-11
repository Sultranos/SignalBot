"""Hygiène du dépôt public : aucune donnée personnelle, modèle .env complet et exclusions .gitignore."""
import hashlib
import re
import unittest
from pathlib import Path

from dotenv import dotenv_values

from v2.config.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
IGNORED_DIRS = {"build", "dist", "data", "logs", "mt5_instances", ".venv", "venv", ".git", "__pycache__"}
TEXT_SUFFIXES = {".py", ".md", ".txt", ".example", ".gitignore", ".toml", ".ini", ".json"}
# Empreintes SHA-256 (le test ne contient jamais les valeurs elles-mêmes) : numéros de compte et prénoms/identifiants personnels.
FORBIDDEN_NUMBERS = {
    "4c85f74cd2e05a8ed942c8dd3e30d8059ecce2bdbe27901f3a26bbcb10b242bf", "9f5d071cfa6a8503b25f44e1b0b989226e8bbddba8cb8e0f029c1e315faa6eea",
    "f0da9365748183ae45b11eff53b9e37c2d8308bbaf0ce637bf78f9ac483b1c79", "f5f4e74cef73107ef672013c46b467631b58e7a63510f2d1a2ed8b0ea335cb9c",
    "53a9277c939108bdeb4c5b97cd0a53c8fc8a625412115c4cb49d880c80e26324", "154029406dbd9ed0518250e5b4a85dc609879b1ac5b0fd0933a3cbee2053f22b",
    "2ba279d2786d1c871a6ac8cebe45e5638881aa0da2c06e4ca6e4be9f68cc3deb",
}
FORBIDDEN_WORDS = {
    "4ff17bc8ee5f240c792b8a41bfa2c58af726d83b925cf696af0c811627714c85", "9195c7b9bb56d375948ba058cddea1982b49864e12c700de58d69c5c72dbd075",
    "45390165fce0bae9bf04313a098b2a42d5d727bf90d4be040f01ec0f7fee969d",
}
REQUIRED_IGNORES = (
    ".env", "*.env", "accounts.json", "*.db", "*.db-wal", "*.db-shm", "*.sqlite*", "*.session*", "*.jsonl",
    "data/", "logs/", "mt5_instances/", "dist/", "build/", "__pycache__/", "*.pyc", ".pytest_cache/", "*.spec",
)


def tracked_text_files():
    for path in sorted(ROOT.rglob("*")):
        relative = path.relative_to(ROOT)
        if path.is_file() and not IGNORED_DIRS.intersection(relative.parts) and (path.suffix in TEXT_SUFFIXES or path.name in {".gitignore", ".env.example"}):
            yield relative, path.read_text(encoding="utf-8", errors="ignore")


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class PrivacyAuditTests(unittest.TestCase):
    def test_no_real_account_number_or_personal_name_is_hardcoded(self):
        for relative, text in tracked_text_files():
            for number in re.findall(r"\d{9,11}", text):
                self.assertNotIn(digest(number), FORBIDDEN_NUMBERS, f"{relative} contient un numéro de compte réel")
            for word in set(re.findall(r"[A-Za-z]+", text)):
                self.assertNotIn(digest(word.lower()), FORBIDDEN_WORDS, f"{relative} contient un nom personnel")

    def test_no_telegram_secret_is_hardcoded_in_the_sources(self):
        pattern = re.compile(r"""api_hash\s*=\s*["'][0-9a-fA-F]{32}["']""")
        for relative, text in tracked_text_files():
            self.assertIsNone(pattern.search(text), f"{relative} contient un api_hash en dur")


class PublicTemplatesTests(unittest.TestCase):
    def test_gitignore_blocks_secrets_local_data_and_build_outputs(self):
        lines = {line.strip() for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()}
        self.assertEqual([pattern for pattern in REQUIRED_IGNORES if pattern not in lines], [])

    def test_env_example_is_loadable_and_declares_every_variable_read_by_settings(self):
        values = dotenv_values(ROOT / ".env.example")
        Settings.load(env={k: v for k, v in values.items() if v is not None})
        declared = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", (ROOT / ".env.example").read_text(encoding="utf-8"), re.M))
        source = (ROOT / "config" / "settings.py").read_text(encoding="utf-8")
        read = set(re.findall(r"(?:reader\.get|values\.get)\(\s*\"([A-Z][A-Z0-9_]+)\"", source))
        self.assertEqual(sorted(read - declared), [])

    def test_env_example_contains_only_placeholder_secrets(self):
        values = dotenv_values(ROOT / ".env.example")
        self.assertEqual(values["TELEGRAM_API_ID"], "1234567")
        self.assertEqual(set(values["TELEGRAM_API_HASH"]) - set("0123456789abcdef"), set())
        self.assertTrue(values["TELEGRAM_PHONE"].startswith("+1555"))

    def test_requirements_list_every_runtime_and_build_dependency(self):
        text = (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
        for package in ("customtkinter", "metatrader5", "telethon", "keyring", "python-dotenv", "matplotlib", "pillow",
                        "numpy", "pyinstaller"):
            self.assertRegex(text, rf"(?m)^{package}\b", package)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.iss = (ROOT / "installer.iss").read_text(encoding="utf-8")

    def test_the_version_is_consistent_everywhere(self):
        from v2 import __version__
        self.assertEqual(__version__, "2.2.0")
        self.assertIn(f'#define MyAppVersion "{__version__}"', self.iss)
        self.assertIn(__version__, (ROOT / "README.md").read_text(encoding="utf-8"))
        self.assertIn(f"`{__version__}`", (ROOT / "RELEASE_NOTES_V2.md").read_text(encoding="utf-8").splitlines()[2])

    def test_installs_per_user_without_administrator_rights(self):
        for line in ("AppName=SignalBot V2", "AppVersion={#MyAppVersion}", r"DefaultDirName={localappdata}\SignalBotV2",
                     "PrivilegesRequired=lowest", r"OutputDir=..\dist\installer",
                     "OutputBaseFilename=SignalBotV2_Setup_{#MyAppVersion}", "Compression=lzma2", "SolidCompression=yes"):
            self.assertIn(line, self.iss.splitlines())

    def test_user_data_is_neither_shipped_nor_overwritten_nor_removed(self):
        files = next(line for line in self.iss.splitlines() if line.startswith("Source:"))
        for pattern in ("data\\*", "logs\\*", ".env", "*.db", "*.session*"):
            self.assertIn(pattern, files.split('Excludes: "')[1].split('"')[0].split(","))
        for folder in ("data", "logs"):
            self.assertRegex(self.iss, rf'Name: "{{app}}\\{folder}"; Flags: uninsneveruninstall')

    def test_silent_updates_can_replace_and_relaunch_the_running_application(self):
        lines = self.iss.splitlines()
        self.assertIn("CloseApplications=yes", lines)
        self.assertIn("RestartApplications=yes", lines)
        run = [line for line in lines if line.startswith("Filename:") and "SignalBotV2.exe" in line]
        self.assertTrue(any("skipifsilent" in line for line in run))  # assistant interactif : case « lancer »
        self.assertTrue(any("Check: WizardSilent and AppNotRunning" in line and "skipifsilent" not in line for line in run))
        self.assertIn("function AppNotRunning: Boolean;", self.iss)

    def test_shortcuts_point_to_the_executable_and_the_desktop_one_is_optional(self):
        self.assertIn(r'Name: "{group}\SignalBot V2"; Filename: "{app}\SignalBotV2.exe"', self.iss)
        self.assertIn(r'Name: "{autodesktop}\SignalBot V2"; Filename: "{app}\SignalBotV2.exe"; Tasks: desktopicon', self.iss)
        self.assertRegex(self.iss, r'Name: "desktopicon";.*Flags: unchecked')


if __name__ == "__main__":
    unittest.main()
