#!/usr/bin/env python3
"""Unit tests for download-resilience fixes (run 72 post-mortem).

- FlareSolverr per-host circuit breaker: repeated Cloudflare challenge
  timeouts for one host fail fast instead of re-solving per candidate
  version (pinterest burned ~21 min that way).
- Clearance (cookies + bound UA) carried from a solved page to the
  session that downloads the file (APKPure page solved, file 403).
- Downloader bailout after consecutive blocked file downloads.
- APKPure API version list cached per package.

Mocks only, no network. src.flaresolverr is stdlib-only and loaded by
path so its tests run even without curl_cffi/bs4; the downloader/APKPure
tests skip cleanly when those deps are absent (same as
test_download_and_post.py).

Run: python3 tests/test_download_resilience.py
"""
import importlib.util
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _load_flaresolverr():
    spec = importlib.util.spec_from_file_location(
        "flaresolverr_under_test", ROOT / "src" / "flaresolverr.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fs = _load_flaresolverr()


class CircuitBreaker(unittest.TestCase):
    def setUp(self):
        fs.reset_circuit()

    def _failing_solve(self, url):
        err = urllib.error.HTTPError(url, 500, "Internal Server Error",
                                     hdrs=None, fp=None)
        with mock.patch.object(fs, "_is_available", return_value=True), \
                mock.patch.object(fs.urllib.request, "urlopen",
                                  side_effect=err) as urlopen:
            result = fs.solve(url, timeout=25)
        return result, urlopen

    def test_opens_after_threshold_and_fails_fast(self):
        url = "https://apkcombo.com/search/com.pinterest/download/phone-14.47.0-apk"
        for _ in range(fs._CIRCUIT_THRESHOLD):
            result, _ = self._failing_solve(url)
            self.assertIsNone(result)
        self.assertTrue(fs.circuit_open(url))
        # Next solve must not even attempt the network.
        with mock.patch.object(fs, "_is_available", return_value=True), \
                mock.patch.object(fs.urllib.request, "urlopen") as urlopen:
            self.assertIsNone(fs.solve(url, timeout=25))
        urlopen.assert_not_called()

    def test_other_host_unaffected(self):
        url = "https://www.apkmirror.com/apk/pinterest/pinterest-pinterest/"
        for _ in range(fs._CIRCUIT_THRESHOLD):
            self._failing_solve(url)
        self.assertTrue(fs.circuit_open(url))
        self.assertFalse(fs.circuit_open("https://apkpure.net/pinterest/"))

    def test_success_resets_count(self):
        url = "https://pinterest.en.aptoide.com/versions"
        self._failing_solve(url)
        self.assertFalse(fs.circuit_open(url))
        body = (b'{"status": "ok", "solution": {"response": "<html>",'
                b' "cookies": [], "userAgent": "BrowserUA/1.0",'
                b' "url": "https://pinterest.en.aptoide.com/versions"}}')
        resp = mock.MagicMock()
        resp.status = 200
        resp.read.return_value = body
        resp.__enter__ = mock.Mock(return_value=resp)
        resp.__exit__ = mock.Mock(return_value=False)
        with mock.patch.object(fs, "_is_available", return_value=True), \
                mock.patch.object(fs.urllib.request, "urlopen",
                                  return_value=resp):
            result = fs.solve(url, timeout=45)
        self.assertEqual(result["user_agent"], "BrowserUA/1.0")
        self.assertEqual(fs._host_failures.get("pinterest.en.aptoide.com", 0), 0)


class ClearanceCarry(unittest.TestCase):
    def test_apply_clearance_sets_cookies_and_ua(self):
        session = mock.MagicMock()
        session.headers = {}
        fs.apply_clearance(session, {"cf_clearance": "abc"}, "BrowserUA/1.0",
                           domains=(".apkpure.net", ".apkpure.com"))
        calls = [c.args for c in session.cookies.set.call_args_list]
        self.assertEqual(calls, [("cf_clearance", "abc"),
                                 ("cf_clearance", "abc")])
        domains = [c.kwargs["domain"]
                   for c in session.cookies.set.call_args_list]
        self.assertEqual(domains, [".apkpure.net", ".apkpure.com"])
        self.assertEqual(session.headers["User-Agent"], "BrowserUA/1.0")

    def test_get_with_bypass_carries_user_agent(self):
        solved = {"html": "<html>", "cookies": {"cf_clearance": "abc"},
                  "user_agent": "BrowserUA/1.0",
                  "url": "https://apkpure.net/x/download/1.0"}
        with mock.patch.object(fs, "solve", return_value=solved):
            resp = fs.get_with_bypass("https://apkpure.net/x/download/1.0",
                                      session=None, timeout=60)
        self.assertEqual(resp.user_agent, "BrowserUA/1.0")
        self.assertEqual(resp.cookies, {"cf_clearance": "abc"})


class _BlockedError(Exception):
    def __init__(self, status_code=403):
        super().__init__(f"HTTP Error {status_code}: ")
        self.response = mock.Mock(status_code=status_code)


class DownloaderBailout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from src import downloader
        except Exception as e:  # curl_cffi/bs4 missing etc.
            raise unittest.SkipTest(f"src unavailable: {e}")
        cls.dl = downloader

    def test_blocked_error_classification(self):
        dl = self.dl
        self.assertTrue(dl._is_blocked_download_error(_BlockedError(403)))
        self.assertTrue(dl._is_blocked_download_error(_BlockedError(429)))
        self.assertFalse(dl._is_blocked_download_error(_BlockedError(404)))
        self.assertFalse(dl._is_blocked_download_error(ValueError("nope")))

    def test_bails_after_consecutive_blocked_downloads(self):
        import json
        import os
        import tempfile
        dl = self.dl
        versions = ["14.47.0", "14.46.0", "14.45.0", "14.44.0"]
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            os.chdir(td)
            try:
                cfg_dir = Path("apps/apkpure")
                cfg_dir.mkdir(parents=True)
                (cfg_dir / "testapp.json").write_text(json.dumps(
                    {"name": "testapp", "package": "com.example",
                     "version": ""}))
                with mock.patch.object(
                        dl.utils, "get_supported_versions",
                        return_value=versions), \
                        mock.patch.object(
                            dl.apkpure, "get_download_links",
                            return_value=[]), \
                        mock.patch.object(
                            dl.apkpure, "get_download_link",
                            return_value="https://d.apkpure.com/x.apk") as link, \
                        mock.patch.object(
                            dl, "_download_links",
                            side_effect=_BlockedError(403)):
                    path, version, _ = dl.download_platform(
                        "testapp", "apkpure", "cli.jar", "patches.mpp")
            finally:
                os.chdir(cwd)
        self.assertIsNone(path)
        # Two blocked downloads, then bail -- not all four candidates.
        self.assertEqual(link.call_count, dl._BLOCKED_DOWNLOAD_BAILOUT)


class ApkpureApiCache(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from src import apkpure
        except Exception as e:
            raise unittest.SkipTest(f"src unavailable: {e}")
        cls.apkpure = apkpure

    def test_api_versions_cached_per_package(self):
        ap = self.apkpure
        ap._api_cache.clear()
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"version_list": [
            {"version_name": "1.0", "asset": {"urls": ["https://x/y.apk"]}}]}
        with mock.patch.object(ap.session, "get", return_value=resp) as get:
            first = ap._api_versions("com.example")
            second = ap._api_versions("com.example")
        self.assertEqual(first, second)
        get.assert_called_once()
        ap._api_cache.clear()


if __name__ == "__main__":
    unittest.main(verbosity=2)
