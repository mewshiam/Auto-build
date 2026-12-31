#!/usr/bin/env python3
"""Unit tests for the APKMirror download fix + telegram caption.

Mocks only, no network. Skips cleanly when optional deps are absent.

Run: python3 tests/test_download_and_post.py
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class TelegramCaption(unittest.TestCase):
    def test_caption_has_version_date_patches_link(self):
        from pipeline import telegram
        caption = telegram.build_caption(
            "wps-office", "HaiGH-Space", "26.11.2",
            "https://example.invalid/wps.apk", True,
            date_str="۱۰ دی ۱۴۰۵")
        self.assertIn("WPS Office", caption)
        self.assertIn("26.11.2", caption)
        self.assertIn("Unlock Premium & VIP", caption)
        self.assertIn("https://example.invalid/wps.apk", caption)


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
