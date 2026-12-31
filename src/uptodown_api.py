"""Uptodown mobile (app) API client.

Uptodown's website download flow sits behind Cloudflare Turnstile, which
GitHub-hosted runner IPs cannot pass.  The official Android client instead
talks to an anonymous ``www.uptodown.app`` API: a signed anonymous
identifier is exchanged for a short-lived bearer token, and a catalog
``file id`` resolves to a signed ``dw.uptodown.com`` download URL.  That
path skips Turnstile entirely (same flow Obtainium and upstream
RookieEnough/Morphe-AutoBuilds use).

The HMAC key / client version are the anonymous client credentials shipped
inside the Android app; both are env-overridable so a rotated key can be
patched in CI without a code change.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time

import requests

DEFAULT_API_HOST = "https://www.uptodown.app"
DEFAULT_HMAC_KEY = "MDGMXUMdvHJBG/vjdFgmqX6LUdy7ecfwvYNd0gyfOCs="
DEFAULT_CLIENT_VERSION = "739"
DEFAULT_USER_AGENT = (
    "Dalvik/2.1.0 (Linux; U; Android 16; Pixel 8 Pro Build/BP4A.260205.001)"
)
PLATFORM_ID = "13"  # Android
LANG = "en"
REQUEST_TIMEOUT = 30

_token: str | None = None
_token_expiry: float = 0.0


def _api_host() -> str:
    return (os.environ.get("UPTODOWN_API_HOST") or DEFAULT_API_HOST).rstrip("/")


def _headers(token: str | None = None, *, for_auth: bool = False) -> dict:
    headers = {
        "User-Agent": os.environ.get("UPTODOWN_API_USER_AGENT") or DEFAULT_USER_AGENT,
        "Identificador": "Uptodown_Android",
        "Identificador-Version": (
            os.environ.get("UPTODOWN_API_CLIENT_VERSION") or DEFAULT_CLIENT_VERSION
        ),
    }
    if for_auth:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _request(method: str, url: str, **kwargs):
    kwargs.setdefault("timeout", REQUEST_TIMEOUT)
    for attempt in range(2):
        try:
            response = requests.request(method, url, **kwargs)
        except requests.RequestException as exc:
            logging.debug("Uptodown API %s %s failed: %s", method, url, exc)
            if attempt == 0:
                time.sleep(1.5)
                continue
            return None
        if response.status_code in (429, 500, 502, 503, 504) and attempt == 0:
            time.sleep(1.5)
            continue
        return response
    return None


def _jwt_expiry(token: str) -> float | None:
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parts[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode()
        )
    except (ValueError, UnicodeDecodeError):
        return None
    expiry = claims.get("exp") if isinstance(claims, dict) else None
    return float(expiry) if isinstance(expiry, (int, float)) else None


def reset_session() -> None:
    global _token, _token_expiry
    _token = None
    _token_expiry = 0.0


def get_token(force_refresh: bool = False) -> str | None:
    global _token, _token_expiry
    now = time.time()
    if not force_refresh and _token and now < _token_expiry - 60:
        return _token
    identifier = secrets.token_hex(8)
    timestamp = str(int(now))
    key = os.environ.get("UPTODOWN_API_HMAC_KEY") or DEFAULT_HMAC_KEY
    signature = hmac.new(
        key.encode(), timestamp.encode(), hashlib.sha256
    ).hexdigest()
    form = {
        "identifier": identifier,
        "id_plataforma": PLATFORM_ID,
        "lang": LANG,
        "unixtime": timestamp,
        "hmac": signature,
    }
    response = _request(
        "POST",
        f"{_api_host()}/eapi/auth/token?identifier={identifier}",
        data=form,
        headers=_headers(for_auth=True),
    )
    if response is None or response.status_code != 200:
        logging.warning(
            "Uptodown mobile API auth failed (HTTP %s)",
            getattr(response, "status_code", "unreachable"),
        )
        return None
    try:
        token = response.json().get("token")
    except ValueError:
        return None
    expiry = _jwt_expiry(token) if isinstance(token, str) else None
    if not token or expiry is None:
        logging.warning("Uptodown mobile API auth returned no usable token")
        return None
    _token, _token_expiry = token, expiry
    logging.info(
        "Uptodown mobile API session established (valid %d min)",
        max(0, int((expiry - now) // 60)),
    )
    return token


def resolve_download_url(app_code, file_id) -> str | None:
    """Resolve a catalog file id to a signed dw.uptodown.com URL, or None."""
    app_code = str(app_code or "").strip()
    file_id = str(file_id or "").strip()
    if not app_code or not file_id:
        return None
    url = f"{_api_host()}/eapi/apps/{app_code}/file/{file_id}/downloadUrl"
    for attempt in range(2):
        token = get_token(force_refresh=attempt > 0)
        if not token:
            return None
        response = _request("GET", url, headers=_headers(token))
        if response is None:
            return None
        if response.status_code == 401 and attempt == 0:
            continue
        if response.status_code != 200:
            logging.debug(
                "Uptodown API downloadUrl app %s file %s HTTP %s",
                app_code, file_id, response.status_code,
            )
            return None
        try:
            body = response.json()
        except ValueError:
            return None
        if not isinstance(body, dict) or body.get("success") != 1:
            return None
        data = body.get("data")
        download_url = data.get("downloadURL") if isinstance(data, dict) else None
        if isinstance(download_url, str) and download_url.startswith(("http://", "https://")):
            return download_url
        return None
    return None
