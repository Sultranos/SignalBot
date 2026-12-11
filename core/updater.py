"""Mise à jour via GitHub Releases : bibliothèque standard uniquement (aucune dépendance de plus pour PyInstaller).

`check_for_update` ne lève jamais : toute panne (réseau, HTTP, JSON) est décrite dans `UpdateInfo.error`.
`download_and_install_update` ne lance un installateur que dans l'exécutable compilé ; depuis les sources, elle ouvre
seulement la page de la release.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from v2 import __version__

logger = logging.getLogger(__name__)

REPO = "Sultranos/SignalBot"
RELEASES_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
USER_AGENT = "SignalBotV2-Updater"
CHECK_TIMEOUT_S = 5
DOWNLOAD_TIMEOUT_S = 30  # par lecture réseau, pas pour tout le téléchargement
MIN_INSTALLER_BYTES = 1024 * 1024
INSTALLER_ARGS = ("/SILENT", "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS")
CHUNK_BYTES = 64 * 1024
MAX_JSON_BYTES = 2_000_000

_VERSION_RE = re.compile(r"^\s*[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_SETUP_RE = re.compile(r"^SignalBotV2_Setup_.*\.exe$", re.IGNORECASE)

Version = tuple[int, int, int]
Opener = Callable[..., Any]


class UpdateError(RuntimeError):
    """Échec du téléchargement ou du lancement de l'installateur (message affichable à l'utilisateur)."""


@dataclass(frozen=True)
class UpdateInfo:
    available: bool = False
    current_version: str = ""
    latest_version: str = ""
    release_notes: str = ""
    asset_name: str = ""
    download_url: str = ""
    html_url: str = ""
    error: str = ""
    sha256: str = ""  # empreinte publiée par GitHub pour l'asset, vérifiée après le téléchargement


# --------------------------------------------------------------------------- versions

def parse_version(raw: str | None) -> Version | None:
    """`v2.10.0` -> (2, 10, 0) ; un suffixe (`-rc1`) est ignoré ; None si aucun numéro n'est lisible."""
    match = _VERSION_RE.match(raw or "")
    if match is None:
        return None
    major, minor, patch = (int(part or 0) for part in match.groups())
    return major, minor, patch


def is_newer(latest: str | None, current: str | None) -> bool:
    new, old = parse_version(latest), parse_version(current)
    return new is not None and old is not None and new > old


# --------------------------------------------------------------------------- GitHub

def _is_github_url(url: str, path_prefix: str) -> bool:
    parts = urllib.parse.urlparse(url or "")
    return parts.scheme == "https" and parts.hostname == "github.com" and parts.path.startswith(path_prefix)


def find_installer_asset(assets: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Asset `.exe` de la release : `SignalBotV2_Setup_*.exe` en priorité, sinon le premier `.exe` ; jamais une URL hors du dépôt."""
    candidates = [
        a for a in assets
        if isinstance(a, Mapping) and str(a.get("name", "")).lower().endswith(".exe")
        and _is_github_url(str(a.get("browser_download_url", "")), f"/{REPO}/releases/download/")
    ]
    for asset in candidates:
        if _SETUP_RE.match(str(asset["name"])):
            return asset
    return candidates[0] if candidates else None


def _describe_http_error(error: urllib.error.HTTPError) -> str:
    if error.code == 404:
        return "aucune release publiée sur GitHub (HTTP 404)"
    if error.code in (403, 429):
        return f"limite de requêtes GitHub atteinte (HTTP {error.code}), réessayez plus tard"
    return f"GitHub a répondu HTTP {error.code}"


def _read_release(opener: Opener, url: str, timeout: float) -> Mapping[str, Any]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    with opener(request, timeout=timeout) as response:
        data = json.loads(response.read(MAX_JSON_BYTES).decode("utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError("objet JSON attendu")
    return data


def check_for_update(current: str = __version__, *, opener: Opener = urllib.request.urlopen, url: str = RELEASES_URL,
                     timeout: float = CHECK_TIMEOUT_S) -> UpdateInfo:
    try:
        release = _read_release(opener, url, timeout)
    except urllib.error.HTTPError as exc:
        return UpdateInfo(current_version=current, error=_describe_http_error(exc))
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        return UpdateInfo(current_version=current, error=f"réseau indisponible ({reason})")
    except ValueError:  # JSON invalide ou encodage illisible
        return UpdateInfo(current_version=current, error="réponse de GitHub illisible")

    tag = str(release.get("tag_name") or "").strip()
    latest = parse_version(tag)
    if latest is None:
        return UpdateInfo(current_version=current, error=f"numéro de version illisible dans la release ({tag or 'vide'})")
    html_url = str(release.get("html_url") or "")
    asset = find_installer_asset(release.get("assets") if isinstance(release.get("assets"), list) else [])
    digest = str((asset or {}).get("digest") or "")
    return UpdateInfo(
        available=not release.get("draft") and not release.get("prerelease") and is_newer(tag, current),
        current_version=current, latest_version=tag.lstrip("vV"), release_notes=str(release.get("body") or "").strip(),
        asset_name=str(asset["name"]) if asset else "", download_url=str(asset["browser_download_url"]) if asset else "",
        html_url=html_url if _is_github_url(html_url, f"/{REPO}/") else RELEASES_PAGE,
        sha256=digest.split(":", 1)[1].lower() if digest.lower().startswith("sha256:") else "",
    )


# --------------------------------------------------------------------------- installation

def _download(info: UpdateInfo, on_progress: Callable[[int, int], None] | None, opener: Opener, directory: str | Path) -> Path:
    name = os.path.basename(info.asset_name) or "SignalBotV2_Setup.exe"  # nom venu du réseau : jamais de chemin
    target = Path(directory) / name
    partial = target.with_name(name + ".part")
    request = urllib.request.Request(info.download_url, headers={"User-Agent": USER_AGENT})
    digest, size, total = hashlib.sha256(), 0, 0
    try:
        with opener(request, timeout=DOWNLOAD_TIMEOUT_S) as response, open(partial, "wb") as out:
            total = int(response.headers.get("Content-Length") or 0)
            while True:
                chunk = response.read(CHUNK_BYTES)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                size += len(chunk)
                if on_progress is not None:
                    on_progress(size, total)
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        partial.unlink(missing_ok=True)
        raise UpdateError(f"téléchargement impossible : {getattr(exc, 'reason', exc)}") from exc
    problem = ""
    if size <= MIN_INSTALLER_BYTES:
        problem = f"fichier trop petit ({size} octets) : téléchargement invalide"
    elif total and size != total:
        problem = f"téléchargement incomplet ({size}/{total} octets)"
    elif info.sha256 and digest.hexdigest() != info.sha256:
        problem = "empreinte SHA-256 différente de celle publiée par GitHub"
    if problem:
        partial.unlink(missing_ok=True)
        raise UpdateError(problem)
    os.replace(partial, target)
    return target


def download_and_install_update(
    update_info: UpdateInfo, on_progress: Callable[[int, int], None] | None = None, *,
    on_before_exit: Callable[[], None] | None = None, opener: Opener = urllib.request.urlopen,
    popen: Callable[..., Any] = subprocess.Popen, exit_func: Callable[[int], Any] = os._exit,
    open_browser: Callable[[str], bool] = webbrowser.open, download_dir: str | Path | None = None,
) -> str:
    """Retourne "browser" (page de la release ouverte) ou "installer" (installateur lancé, application arrêtée).

    `on_progress(octets_reçus, octets_total)` ; le total vaut 0 s'il est inconnu. Lève `UpdateError`.
    """
    if not getattr(sys, "frozen", False) or not update_info.download_url:
        page = update_info.html_url if _is_github_url(update_info.html_url, f"/{REPO}/") else RELEASES_PAGE
        if not open_browser(page):
            raise UpdateError("impossible d'ouvrir le navigateur par défaut")
        return "browser"

    installer = _download(update_info, on_progress, opener, download_dir or tempfile.gettempdir())
    try:
        # Détaché : l'installateur doit survivre à l'arrêt de cette application.
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        popen([str(installer), *INSTALLER_ARGS], creationflags=flags)
    except OSError as exc:
        raise UpdateError(f"lancement de l'installateur impossible : {exc}") from exc
    logger.info("Installateur %s lancé : arrêt de l'application", installer.name)
    if on_before_exit is not None:
        try:
            on_before_exit()
        except Exception:
            logger.exception("Arrêt propre avant mise à jour en erreur")
    exit_func(0)
    return "installer"
