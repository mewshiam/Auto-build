#!/usr/bin/env python3
"""Unit tests for the Uptodown mobile-API download path (mocks only).

The website download flow is Turnstile-guarded in CI; the Android client's
anonymous API resolves catalog file ids to signed dw.uptodown.com URLs.
Variant candidates must all be offered so the downloader's versionCode
gate can reject wrong build variants of the same versionName.

Run: python3 tests/test_uptodown_api.py
"""
import base64
import importlib.util
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, ROOT / relpath)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


api = _load("uptodown_api_under_test", "src/uptodown_api.py")


def _jwt(exp):
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"header.{payload}.sig"


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body or {}

    def json(self):
        return self._body


class TokenTests(unittest.TestCase):
    def setUp(self):
        api.reset_session()

    def test_token_cached_until_expiry(self):
        calls = []

        def fake_request(method, url, **kw):
            calls.append((method, url, kw))
            return FakeResponse(200, {"token": _jwt(time.time() + 3600)})

        with mock.patch.object(api, "_request", fake_request):
            self.assertTrue(api.get_token())
            self.assertTrue(api.get_token())
        self.assertEqual(len(calls), 1)
        method, url, kw = calls[0]
        self.assertEqual(method, "POST")
        self.assertIn("/eapi/auth/token?identifier=", url)
        self.assertEqual(kw["data"]["id_plataforma"], "13")
        self.assertIn("hmac", kw["data"])

    def test_auth_failure_returns_none(self):
        with mock.patch.object(api, "_request",
                               lambda *a, **k: FakeResponse(403, {})):
            self.assertIsNone(api.get_token())


class ResolveTests(unittest.TestCase):
    def setUp(self):
        api.reset_session()

    def test_resolve_download_url(self):
        def fake_request(method, url, **kw):
            if "auth/token" in url:
                return FakeResponse(200, {"token": _jwt(time.time() + 3600)})
            self.assertIn("/eapi/apps/123/file/456/downloadUrl", url)
            self.assertTrue(kw["headers"]["Authorization"].startswith("Bearer "))
            return FakeResponse(200, {"success": 1, "data": {
                "downloadURL": "https://dw.uptodown.com/dwn/abc"}})

        with mock.patch.object(api, "_request", fake_request):
            self.assertEqual(api.resolve_download_url(123, 456),
                             "https://dw.uptodown.com/dwn/abc")

    def test_resolve_failure_returns_none(self):
        def fake_request(method, url, **kw):
            if "auth/token" in url:
                return FakeResponse(200, {"token": _jwt(time.time() + 3600)})
            return FakeResponse(200, {"success": 0})

        with mock.patch.object(api, "_request", fake_request):
            self.assertIsNone(api.resolve_download_url(123, 456))
            self.assertIsNone(api.resolve_download_url("", 456))
            self.assertIsNone(api.resolve_download_url(123, ""))


try:
    from src import uptodown
    HAVE_UPTODOWN = True
except Exception:
    HAVE_UPTODOWN = False


@unittest.skipUnless(HAVE_UPTODOWN, "uptodown deps unavailable")
class VariantOrderingTests(unittest.TestCase):
    def test_universal_prefers_full_then_arm64(self):
        variants = [("armeabi-v7a", "1"), ("arm64-v8a", "2"),
                    ("arm64-v8a + armeabi-v7a", "3"), ("x86_64", "4")]
        self.assertEqual(uptodown._ordered_variant_ids(variants, "universal"),
                         ["3", "2", "1", "4"])

    def test_requested_arch_first_but_all_kept(self):
        variants = [("armeabi-v7a", "1"), ("arm64-v8a", "2")]
        self.assertEqual(uptodown._ordered_variant_ids(variants, "arm64-v8a"),
                         ["2", "1"])


if __name__ == "__main__":
    unittest.main()
