import hashlib
import io
import json
import os
import socket
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from v2 import __version__
from v2.core import updater
from v2.core.updater import (
    UpdateError, UpdateInfo, check_for_update, download_and_install_update, find_installer_asset, is_newer, parse_version,
)

DOWNLOAD = "https://github.com/Sultranos/SignalBot/releases/download/v2.3.0/"
SETUP = "SignalBotV2_Setup_2.3.0.exe"
PAYLOAD = b"MZ" + os.urandom(1024 * 1024 + 4096)  # un peu plus de 1 Mo


def asset(name, url=None, **extra):
    return {"name": name, "browser_download_url": url or DOWNLOAD + name, **extra}


def release(tag="v2.3.0", assets=None, **extra):
    data = {"tag_name": tag, "body": "- Nouveauté A\n- Correctif B", "html_url": "https://github.com/Sultranos/SignalBot/releases/tag/" + tag,
            "assets": [asset(SETUP)] if assets is None else assets, "draft": False, "prerelease": False}
    data.update(extra)
    return data


class FakeResponse:
    def __init__(self, payload=b"", headers=None):
        self._buffer, self.headers = io.BytesIO(payload), headers or {}

    def read(self, size=-1):
        return self._buffer.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Remplace urlopen : rejoue une réponse (ou lève une erreur) et garde les requêtes reçues."""

    def __init__(self, outcome):
        self.outcome, self.requests = outcome, []

    def __call__(self, request, timeout=None):
        self.requests.append((request, timeout))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def json_opener(data):
    return FakeOpener(FakeResponse(json.dumps(data).encode("utf-8")))


class VersionTests(unittest.TestCase):
    def test_tags_are_cleaned_and_parsed(self):
        self.assertEqual(parse_version("v2.2.0"), (2, 2, 0))
        self.assertEqual(parse_version("V2.10.0"), (2, 10, 0))
        self.assertEqual(parse_version("2.1"), (2, 1, 0))
        self.assertEqual(parse_version(" 3 "), (3, 0, 0))
        self.assertEqual(parse_version("2.2.0-rc1"), (2, 2, 0))

    def test_unreadable_versions_are_none(self):
        for raw in ("", None, "latest", "release-2.0", "v"):
            self.assertIsNone(parse_version(raw), raw)

    def test_comparison_is_numeric_not_textual(self):
        self.assertTrue(is_newer("2.2.0", "2.1.0"))
        self.assertTrue(is_newer("v2.10.0", "v2.2.0"))  # "10" > "2" : pas une comparaison de chaînes
        self.assertTrue(is_newer("3.0.0", "2.99.99"))
        self.assertFalse(is_newer("2.2.0", "2.2.0"))
        self.assertFalse(is_newer("2.1.9", "2.2.0"))
        self.assertFalse(is_newer("garbage", "2.2.0"))
        self.assertFalse(is_newer("2.2.0", None))

    def test_the_package_version_is_a_valid_release_number(self):
        self.assertIsNotNone(parse_version(__version__))


class AssetSelectionTests(unittest.TestCase):
    def test_the_setup_installer_wins_over_other_executables(self):
        assets = [asset("portable.exe"), asset("notes.txt"), asset(SETUP), asset("other.exe")]
        self.assertEqual(find_installer_asset(assets)["name"], SETUP)

    def test_setup_name_matching_ignores_case(self):
        self.assertEqual(find_installer_asset([asset("x.exe"), asset("signalbotv2_setup_9.exe")])["name"], "signalbotv2_setup_9.exe")

    def test_any_exe_is_the_fallback_and_none_means_no_asset(self):
        self.assertEqual(find_installer_asset([asset("tool.EXE"), asset("a.zip")])["name"], "tool.EXE")
        self.assertIsNone(find_installer_asset([asset("a.zip"), asset("b.txt")]))
        self.assertIsNone(find_installer_asset([]))

    def test_assets_hosted_outside_the_repository_are_ignored(self):
        evil = [asset(SETUP, "https://evil.example/SignalBotV2_Setup_9.exe"),
                asset("a.exe", "http://github.com/Sultranos/SignalBot/releases/download/v1/a.exe"),
                asset("b.exe", "https://github.com/Other/Repo/releases/download/v1/b.exe"), {"name": "c.exe"}, "garbage"]
        self.assertIsNone(find_installer_asset(evil))


class CheckForUpdateTests(unittest.TestCase):
    def check(self, data, current="2.1.0"):
        opener = json_opener(data)
        return check_for_update(current, opener=opener), opener

    def test_a_newer_release_is_available_with_its_installer_and_notes(self):
        info, opener = self.check(release("v2.2.0", [asset("tool.exe"), asset(SETUP)]))
        self.assertTrue(info.available)
        self.assertEqual((info.current_version, info.latest_version, info.asset_name), ("2.1.0", "2.2.0", SETUP))
        self.assertEqual(info.download_url, DOWNLOAD + SETUP)
        self.assertEqual(info.release_notes, "- Nouveauté A\n- Correctif B")
        self.assertTrue(info.html_url.endswith("/releases/tag/v2.2.0"))
        self.assertEqual(info.error, "")

    def test_the_request_identifies_the_updater_and_times_out_after_five_seconds(self):
        _info, opener = self.check(release())
        request, timeout = opener.requests[0]
        self.assertEqual(request.full_url, "https://api.github.com/repos/Sultranos/SignalBot/releases/latest")
        self.assertEqual(request.get_header("User-agent"), "SignalBotV2-Updater")
        self.assertEqual(timeout, 5)

    def test_same_or_older_release_is_not_an_update(self):
        for tag in ("v2.1.0", "v2.0.9", "2.1.0"):
            self.assertFalse(self.check(release(tag))[0].available, tag)

    def test_double_digit_minor_is_newer_than_a_single_digit_one(self):
        self.assertTrue(self.check(release("v2.10.0"), current="2.2.0")[0].available)

    def test_drafts_and_prereleases_are_never_offered(self):
        self.assertFalse(self.check(release("v9.0.0", draft=True))[0].available)
        self.assertFalse(self.check(release("v9.0.0", prerelease=True))[0].available)

    def test_a_release_without_executable_is_still_reported_but_has_nothing_to_download(self):
        info, _ = self.check(release("v2.2.0", [asset("source.zip")]))
        self.assertEqual((info.available, info.asset_name, info.download_url), (True, "", ""))

    def test_the_published_digest_is_kept(self):
        digest = "ab" * 32
        info, _ = self.check(release("v2.2.0", [asset(SETUP, digest="sha256:" + digest.upper())]))
        self.assertEqual(info.sha256, digest)
        self.assertEqual(self.check(release("v2.2.0", [asset(SETUP, digest="md5:12")]))[0].sha256, "")

    def test_a_foreign_html_url_is_replaced_by_the_releases_page(self):
        info, _ = self.check(release("v2.2.0", html_url="https://evil.example/x"))
        self.assertEqual(info.html_url, updater.RELEASES_PAGE)

    def test_http_404_is_an_error_message_not_a_crash(self):
        error = urllib.error.HTTPError(updater.RELEASES_URL, 404, "Not Found", {}, None)
        info = check_for_update("2.1.0", opener=FakeOpener(error))
        self.assertFalse(info.available)
        self.assertEqual(info.current_version, "2.1.0")
        self.assertIn("404", info.error)

    def test_rate_limit_and_server_errors_are_described(self):
        limit = check_for_update("2.1.0", opener=FakeOpener(urllib.error.HTTPError("u", 403, "Forbidden", {}, None)))
        self.assertIn("limite", limit.error)
        server = check_for_update("2.1.0", opener=FakeOpener(urllib.error.HTTPError("u", 500, "Boom", {}, None)))
        self.assertIn("500", server.error)

    def test_no_network_never_raises(self):
        for failure in (urllib.error.URLError("Name or service not known"), socket.timeout("timed out"),
                        TimeoutError("slow"), ConnectionResetError("reset"), OSError("offline")):
            info = check_for_update("2.1.0", opener=FakeOpener(failure))
            self.assertFalse(info.available, failure)
            self.assertIn("réseau indisponible", info.error)

    def test_invalid_payloads_are_reported(self):
        for body in (b"<html>nope</html>", b"[1, 2]", b"\xff\xfe", b""):
            info = check_for_update("2.1.0", opener=FakeOpener(FakeResponse(body)))
            self.assertFalse(info.available, body)
            self.assertIn("illisible", info.error)

    def test_an_unreadable_tag_is_reported(self):
        info, _ = self.check(release("nightly"))
        self.assertFalse(info.available)
        self.assertIn("nightly", info.error)
        self.assertIn("illisible", self.check({"assets": []})[0].error)


class FakePopen:
    calls = []

    def __call__(self, args, **kwargs):
        FakePopen.calls.append((args, kwargs))


class DownloadAndInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        FakePopen.calls = []
        self.events = []
        self.info = UpdateInfo(True, "2.1.0", "2.3.0", "notes", SETUP, DOWNLOAD + SETUP, "https://github.com/Sultranos/SignalBot/releases/tag/v2.3.0")

    def install(self, opener=None, info=None, *, frozen=True, **kw):
        opener = opener or FakeOpener(FakeResponse(PAYLOAD, {"Content-Length": str(len(PAYLOAD))}))
        kw.setdefault("popen", lambda args, **k: self.events.append("popen") or FakePopen()(args, **k))
        kw.setdefault("exit_func", lambda code: self.events.append(("exit", code)))
        kw.setdefault("open_browser", lambda url: self.events.append(("browser", url)) or True)
        with mock.patch.object(updater.sys, "frozen", frozen, create=True):
            return download_and_install_update(info or self.info, opener=opener, download_dir=self.dir, **kw)

    def test_running_from_sources_only_opens_the_release_page(self):
        opener = FakeOpener(FakeResponse(PAYLOAD))
        with mock.patch.object(updater.sys, "frozen", False, create=True):
            result = download_and_install_update(
                self.info, opener=opener, download_dir=self.dir, popen=FakePopen(),
                exit_func=lambda c: self.events.append("exit"), open_browser=lambda url: self.events.append(("browser", url)) or True)
        self.assertEqual(result, "browser")
        self.assertEqual(self.events, [("browser", self.info.html_url)])
        self.assertEqual((opener.requests, FakePopen.calls, list(self.dir.iterdir())), ([], [], []))  # rien téléchargé ni lancé

    def test_a_missing_frozen_attribute_means_source_mode(self):
        if hasattr(updater.sys, "frozen"):
            self.skipTest("exécuté dans un exécutable gelé")
        result = download_and_install_update(self.info, popen=FakePopen(), exit_func=lambda c: self.events.append("exit"),
                                             open_browser=lambda url: self.events.append(("browser", url)) or True)
        self.assertEqual((result, FakePopen.calls), ("browser", []))

    def test_source_mode_refuses_a_foreign_page_and_reports_a_missing_browser(self):
        evil = UpdateInfo(True, "2.1.0", "2.3.0", html_url="https://evil.example/x")
        self.install(info=evil, frozen=False)
        self.assertEqual(self.events, [("browser", updater.RELEASES_PAGE)])
        with self.assertRaises(UpdateError):
            self.install(frozen=False, open_browser=lambda url: False)

    def test_frozen_mode_downloads_then_launches_the_silent_installer_then_exits_cleanly(self):
        progress = []
        result = self.install(on_progress=lambda done, total: progress.append((done, total)),
                              on_before_exit=lambda: self.events.append("runtime closed"))
        self.assertEqual(result, "installer")
        args, kwargs = FakePopen.calls[0]
        self.assertEqual(args, [str(self.dir / SETUP), "/SILENT", "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"])
        self.assertEqual((self.dir / SETUP).read_bytes(), PAYLOAD)
        self.assertEqual(self.events, ["popen", "runtime closed", ("exit", 0)])  # installateur lancé, runtime fermé, puis arrêt
        self.assertEqual(progress[-1], (len(PAYLOAD), len(PAYLOAD)))
        self.assertTrue(all(b >= a for (a, _), (b, _) in zip(progress, progress[1:])))
        self.assertFalse(list(self.dir.glob("*.part")))

    def test_a_failure_while_closing_the_runtime_never_prevents_the_exit(self):
        def boom():
            raise RuntimeError("shutdown")

        with self.assertLogs("v2.core.updater", level="ERROR"):
            self.install(on_before_exit=boom)
        self.assertEqual(self.events[-1], ("exit", 0))

    def test_the_default_download_folder_is_the_system_temp_folder(self):
        opener = FakeOpener(FakeResponse(PAYLOAD))
        target = Path(tempfile.gettempdir()) / SETUP
        self.addCleanup(lambda: target.unlink(missing_ok=True))
        with mock.patch.object(updater.sys, "frozen", True, create=True):
            download_and_install_update(self.info, opener=opener, popen=FakePopen(), exit_func=lambda c: None)
        self.assertEqual(Path(FakePopen.calls[-1][0][0]), target)
        self.assertTrue(target.is_file())

    def test_a_download_of_one_megabyte_or_less_is_refused_and_removed(self):
        for size in (0, 500, 1024 * 1024):
            opener = FakeOpener(FakeResponse(b"x" * size))
            with self.assertRaises(UpdateError) as ctx:
                self.install(opener)
            self.assertIn("trop petit", str(ctx.exception))
        self.assertEqual((list(self.dir.iterdir()), FakePopen.calls, self.events), ([], [], []))

    def test_an_incomplete_download_is_refused(self):
        opener = FakeOpener(FakeResponse(PAYLOAD, {"Content-Length": str(len(PAYLOAD) + 10)}))
        with self.assertRaises(UpdateError) as ctx:
            self.install(opener)
        self.assertIn("incomplet", str(ctx.exception))
        self.assertEqual((list(self.dir.iterdir()), FakePopen.calls), ([], []))

    def test_the_published_digest_is_enforced(self):
        good = UpdateInfo(**{**self.info.__dict__, "sha256": hashlib.sha256(PAYLOAD).hexdigest()})
        self.assertEqual(self.install(info=good), "installer")
        bad = UpdateInfo(**{**self.info.__dict__, "sha256": "0" * 64})
        FakePopen.calls.clear()
        with self.assertRaises(UpdateError) as ctx:
            self.install(info=bad)
        self.assertIn("SHA-256", str(ctx.exception))
        self.assertEqual(FakePopen.calls, [])

    def test_network_failures_during_the_download_are_update_errors(self):
        for failure in (urllib.error.URLError("offline"), urllib.error.HTTPError("u", 404, "Not Found", {}, None), TimeoutError("slow")):
            with self.assertRaises(UpdateError) as ctx:
                self.install(FakeOpener(failure))
            self.assertIn("téléchargement impossible", str(ctx.exception))
        self.assertEqual((list(self.dir.iterdir()), FakePopen.calls), ([], []))

    def test_an_installer_that_cannot_start_is_reported_without_exiting(self):
        def broken(args, **kwargs):
            raise OSError("blocked by antivirus")

        with self.assertRaises(UpdateError):
            self.install(popen=broken)
        self.assertEqual(self.events, [])

    def test_the_asset_name_from_the_network_can_never_escape_the_download_folder(self):
        sneaky = UpdateInfo(**{**self.info.__dict__, "asset_name": "..\\..\\evil\\Setup.exe"})
        self.install(info=sneaky)
        self.assertEqual(Path(FakePopen.calls[0][0][0]).parent, self.dir)

    def test_without_download_url_even_a_frozen_app_falls_back_to_the_release_page(self):
        no_asset = UpdateInfo(True, "2.1.0", "2.3.0", html_url=self.info.html_url)
        self.assertEqual(self.install(info=no_asset), "browser")
        self.assertEqual(FakePopen.calls, [])


if __name__ == "__main__":
    unittest.main()
