#!/usr/bin/env python3
"""Unit tests for the APKMirror download fix + telegram changed-keys.

Mocks only, no network. Skips cleanly when optional deps are absent.

Run: python3 tests/test_download_and_post.py
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


class TelegramChangedKeys(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import telegram_post
        except Exception as e:  # requests missing etc.
            raise unittest.SkipTest(f"telegram_post unavailable: {e}")
        cls.tp = telegram_post

    def test_changed_keys_exact(self):
        tp = self.tp
        prev = {"a|s|universal": "1.0", "b|s|universal": "2.0"}
        changed = {"a|s|universal"}
        # In changed set, same version (patch-only) -> post.
        self.assertTrue(tp.should_post("a|s|universal", "1.0", prev,
                                       False, changed)[0])
        # Not in changed set -> skip even if newer.
        self.assertFalse(tp.should_post("b|s|universal", "2.1", prev,
                                        False, changed)[0])

    def test_changed_keys_downgrade_blocked(self):
        tp = self.tp
        prev = {"a|s|universal": "1.1"}
        self.assertFalse(tp.should_post("a|s|universal", "1.0", prev,
                                        False, {"a|s|universal"})[0])
        # Forced post overrides the guard.
        self.assertTrue(tp.should_post("a|s|universal", "1.0", prev,
                                       True, {"a|s|universal"})[0])

    def test_legacy_behavior_without_changed_keys(self):
        tp = self.tp
        prev = {"a|s|universal": "1.0"}
        self.assertFalse(tp.should_post("a|s|universal", "1.0", prev,
                                        False, None)[0])
        self.assertTrue(tp.should_post("a|s|universal", "1.1", prev,
                                       False, None)[0])


class _FakeResponse:
    def __init__(self, status_code=200, url="https://www.apkmirror.com/x.apk"):
        self.status_code = status_code
        self.url = url
        self.headers = {"content-length": "4"}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size=8192):
        yield b"APK!"


class ApkmirrorDownload(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from src import apkmirror, downloader
        except Exception as e:  # curl_cffi/bs4 missing etc.
            raise unittest.SkipTest(f"src unavailable: {e}")
        cls.apkmirror = apkmirror
        cls.downloader = downloader

    def test_ua_sync_and_headers(self):
        am = self.apkmirror
        with mock.patch.object(am.session.cookies, "set") as cookie_set, \
                mock.patch.dict(am.session.headers, {}, clear=False):
            am._sync_browser_session({"cf_clearance": "abc"},
                                     "BrowserUA/1.0")
            cookie_set.assert_called_once_with(
                "cf_clearance", "abc", domain=".apkmirror.com")
            self.assertEqual(am.session.headers.get("User-Agent"),
                             "BrowserUA/1.0")
            headers = am.download_headers()
            self.assertEqual(headers["User-Agent"], "BrowserUA/1.0")
            self.assertEqual(headers["Referer"], "https://www.apkmirror.com/")

    def test_download_403_refresh_retry(self):
        dl, am = self.downloader, self.apkmirror
        url = "https://www.apkmirror.com/wp-content/themes/APKMirror/"
        responses = [_FakeResponse(403), _FakeResponse(200)]
        calls = []

        def fake_get(u, stream=True, headers=None):
            calls.append(headers)
            return responses.pop(0)

        import tempfile, os
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            os.chdir(td)
            try:
                with mock.patch.object(dl.session, "get", fake_get), \
                        mock.patch.object(am, "refresh_clearance",
                                          return_value=True) as refresh, \
                        mock.patch.object(
                            am, "download_headers",
                            return_value={"User-Agent": "BrowserUA/1.0",
                                          "Referer": "https://www.apkmirror.com/"}):
                    path = dl.download_resource(url, name="x.apk")
                self.assertEqual(path.read_bytes(), b"APK!")
            finally:
                os.chdir(cwd)
        refresh.assert_called_once()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["User-Agent"], "BrowserUA/1.0")
        self.assertEqual(calls[1]["Referer"], "https://www.apkmirror.com/")

    def test_non_apkmirror_unchanged(self):
        dl = self.downloader
        calls = []

        def fake_get(u, stream=True, headers=None):
            calls.append(headers)
            return _FakeResponse(200, url=u)

        import tempfile, os
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            os.chdir(td)
            try:
                with mock.patch.object(dl.session, "get", fake_get):
                    dl.download_resource("https://github.com/x/y.apk",
                                         name="y.apk")
            finally:
                os.chdir(cwd)
        self.assertEqual(calls, [None])  # no extra headers injected


if __name__ == "__main__":
    unittest.main(verbosity=2)
