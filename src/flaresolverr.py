"""FlareSolverr client for transparent Cloudflare bypass.

Adapted from vietanhbui2000/morphe-apps-builder's HttpClient.
When a request hits a Cloudflare challenge (403/503 or challenge markers),
it falls back to FlareSolverr (a browser automation service) to solve it.

FlareSolverr runs as a Docker service in CI on port 8192.
Set FLARESOLVERR_URL env var to override (default: http://localhost:8192/v1).
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request
from urllib.parse import urlparse


def _flaresolverr_url() -> str:
    return os.environ.get("FLARESOLVERR_URL", "http://localhost:8192/v1")


# --- Per-host circuit breaker ---------------------------------------------
# A Cloudflare challenge that FlareSolverr cannot solve is a property of
# (host, runner IP), not of the app version being requested. Run 72
# (pinterest, 6 candidate versions) proved the cost of ignoring that:
# the same APKMirror app page, Aptoide versions page and APKCombo host
# were re-solved for every version -- 6x ~65s + 6x ~46s + 18x ~27s of
# challenge timeouts, ~21 min of the 25 min build budget, all failing
# identically. After _CIRCUIT_THRESHOLD consecutive solve failures for a
# host, solve() fails fast for that host for the rest of the build; one
# success resets the count. State is module-level, so it is shared across
# candidate versions and across download sources within the build job.
try:
    _CIRCUIT_THRESHOLD = max(
        1, int(os.environ.get("FLARESOLVERR_CIRCUIT_THRESHOLD", "2")))
except ValueError:
    _CIRCUIT_THRESHOLD = 2
_host_failures: dict[str, int] = {}


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def circuit_open(url: str) -> bool:
    """True when this host has repeatedly defeated FlareSolverr this build."""
    return _host_failures.get(_host(url), 0) >= _CIRCUIT_THRESHOLD


def reset_circuit() -> None:
    """Forget all per-host failure counts (tests / new build)."""
    _host_failures.clear()


def _record_result(url: str, ok: bool) -> None:
    host = _host(url)
    if ok:
        _host_failures.pop(host, None)
        return
    _host_failures[host] = _host_failures.get(host, 0) + 1
    if _host_failures[host] == _CIRCUIT_THRESHOLD:
        logging.warning(
            f"FlareSolverr circuit open for {host}: "
            f"{_CIRCUIT_THRESHOLD} consecutive challenge failures; "
            "skipping further solves for this host in this build")


def _is_available() -> bool:
    """Check if FlareSolverr service is reachable."""
    try:
        base = _flaresolverr_url().replace("/v1", "")
        req = urllib.request.Request(
            base, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def _is_cloudflare_challenge(status_code: int, text: str) -> bool:
    """Detect Cloudflare challenge from status code and response text."""
    if status_code in (403, 503):
        return True
    markers = [
        "Just a moment...",
        "cf-chl-bypass",
        "Checking your browser",
        "cloudflare-static",
        "Attention Required",
        "cf-turnstile",
    ]
    return any(m in text for m in markers)


def solve(url: str, timeout: int = 60, wait_seconds: int = 0) -> dict | None:
    """Solve Cloudflare challenge via FlareSolverr.

    Returns dict with 'html', 'cookies', 'user_agent', or None on failure.
    ``wait_seconds`` asks FlareSolverr to let the page settle after load
    (e.g. so JS-rendered tables/links appear) before capturing HTML.
    """
    if circuit_open(url):
        logging.debug(f"FlareSolverr circuit open for {_host(url)}, "
                      f"not solving {url}")
        return None
    if not _is_available():
        logging.debug("FlareSolverr not available, skipping bypass")
        return None

    try:
        body = {
            "cmd": "request.get",
            "url": url,
            "maxTimeout": timeout * 1000,
        }
        if wait_seconds:
            body["waitInSeconds"] = wait_seconds
        payload = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            _flaresolverr_url(),
            data=payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout + 10) as resp:
            if resp.status != 200:
                _record_result(url, ok=False)
                return None
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if data.get("status") != "ok":
                logging.warning(
                    f"FlareSolverr failed for {url}: {data.get('message', 'unknown')}")
                _record_result(url, ok=False)
                return None
            solution = data.get("solution", {})
            _record_result(url, ok=True)
            return {
                "html": solution.get("response", ""),
                "cookies": {
                    c["name"]: c["value"]
                    for c in solution.get("cookies", [])
                    if c.get("name")
                },
                "user_agent": solution.get("userAgent", ""),
                "url": solution.get("url", url),
            }
    except Exception as e:
        # Includes FlareSolverr's HTTP 500 on challenge timeout -- the
        # run-72 failure mode for apkmirror.com / aptoide / apkcombo.
        logging.warning(f"FlareSolverr error for {url}: {e}")
        _record_result(url, ok=False)
        return None


class FlareSolverrResponse:
    """Response-like object for FlareSolverr results."""

    def __init__(self, url: str, html: str, cookies: dict, status_code: int = 200,
                 user_agent: str = ""):
        self.url = url
        self._html = html
        self.cookies = cookies
        # Clearance cookies are bound to the solving browser's UA; callers
        # that go on to download a file must present both (see
        # apply_clearance). Dropping the UA is what 403'd APKMirror file
        # downloads in runs 38-44.
        self.user_agent = user_agent
        self.status_code = status_code
        self.content = html.encode("utf-8", errors="ignore")
        self.text = html
        self.headers = {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")


def apply_clearance(session, cookies: dict, user_agent: str = "",
                    domains=()) -> None:
    """Sync a solved clearance (cookies + bound UA) into a session.

    Without this, a download link scraped from a FlareSolverr-solved page
    is fetched by a session Cloudflare has never cleared, with a UA the
    clearance was not issued to -- run 72 APKPure: page solved for every
    pinterest/discord version, file download 403 every time.
    """
    for domain in domains:
        for name, value in (cookies or {}).items():
            try:
                session.cookies.set(name, value, domain=domain)
            except Exception:
                logging.debug("Could not set clearance cookie for %s", domain)
    if user_agent:
        try:
            session.headers["User-Agent"] = user_agent
        except Exception:
            pass


def get_with_bypass(url: str, session=None, headers: dict | None = None,
                    timeout: int = 30) -> FlareSolverrResponse | None:
    """GET a URL, falling back to FlareSolverr on Cloudflare challenge.

    Args:
        url: URL to fetch
        session: requests-like session to try first (optional)
        headers: headers for the initial request
        timeout: timeout in seconds

    Returns:
        Response-like object, or None on complete failure.
    """
    # Try normal request first
    if session is not None:
        try:
            resp = session.get(url, headers=headers, timeout=timeout)
            # Check for Cloudflare challenge
            text = ""
            try:
                text = resp.text[:5000] if hasattr(resp, 'text') else ""
            except Exception:
                pass
            if not _is_cloudflare_challenge(resp.status_code, text):
                return resp
            logging.info(f"Cloudflare challenge detected for {url}, trying FlareSolverr")
        except Exception as e:
            logging.debug(f"Direct request failed for {url}: {e}")

    # Fall back to FlareSolverr
    result = solve(url, timeout=timeout)
    if result and result["html"]:
        logging.info(f"FlareSolverr bypassed Cloudflare for {url}")
        return FlareSolverrResponse(
            url=result["url"],
            html=result["html"],
            cookies=result["cookies"],
            user_agent=result.get("user_agent", ""),
        )

    logging.warning(f"All fetch methods failed for {url}")
    return None
