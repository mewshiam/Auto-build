"""Minimal GitHub release IO for the pipeline (stdlib only)."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"


class GitHub:
    def __init__(self, token: str = ""):
        self.token = token
        self._release_cache: dict = {}
        self._json_cache: dict = {}

    def _request(self, method, url, token="", payload=None, raw=None,
                 content_type="application/json", timeout=60):
        headers = {"Accept": "application/vnd.github+json",
                   "User-Agent": "auto-build-pipeline"}
        auth = token or self.token
        if auth:
            headers["Authorization"] = f"Bearer {auth}"
        data = raw
        if payload is not None:
            data = json.dumps(payload).encode()
        if data is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        last = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = resp.read().decode(errors="ignore")
                    return resp.status, (json.loads(body) if body else None)
            except urllib.error.HTTPError as e:
                if e.code in (404, 422):
                    return e.code, None
                last = e
                time.sleep(2 * (attempt + 1))
            except Exception as e:
                last = e
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"{method} {url} failed after retries: {last}")

    def get_json(self, url):
        if url in self._json_cache:
            return self._json_cache[url]
        status, data = self._request("GET", url)
        result = data if status == 200 else None
        self._json_cache[url] = result
        return result

    def download_json(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": "auto-build-pipeline"})
        last = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.loads(resp.read().decode())
            except Exception as e:
                last = e
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"download {url} failed: {last}")

    def download_bytes(self, url, timeout=300) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": "auto-build-pipeline"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    # -- the `latest` release -------------------------------------------
    def latest_release(self, repo: str, create_token: str = ""):
        status, data = self._request("GET", f"{API}/repos/{repo}/releases/tags/latest")
        if status == 200 and data:
            return data
        if status != 404:
            raise RuntimeError(f"release lookup {repo}: HTTP {status}")
        if not create_token:
            return None
        status, data = self._request(
            "POST", f"{API}/repos/{repo}/releases", token=create_token,
            payload={"tag_name": "latest", "name": "Latest Patched Apps",
                     "body": "Patched Android apps built by Auto-build.",
                     "draft": False, "prerelease": False})
        if status in (201, 422):
            status, data = self._request("GET", f"{API}/repos/{repo}/releases/tags/latest")
            if status == 200:
                return data
        raise RuntimeError(f"creating release in {repo}: HTTP {status}")

    def replace_asset(self, repo: str, release: dict, name: str,
                      content: bytes, token: str) -> None:
        """Upload an asset, replacing any same-name asset (manifest)."""
        for a in release.get("assets") or []:
            if a.get("name") == name:
                self._request("DELETE", f"{API}/repos/{repo}/releases/assets/{a['id']}",
                              token=token)
        url = (f"{UPLOADS}/repos/{repo}/releases/{release['id']}/assets"
               f"?name={urllib.parse.quote(name)}")
        status, _ = self._request("POST", url, token=token, raw=content,
                                  content_type="application/octet-stream",
                                  timeout=180)
        if status not in (200, 201):
            raise RuntimeError(f"upload {name}: HTTP {status}")

    def delete_asset(self, repo: str, asset_id, token: str) -> bool:
        status, _ = self._request(
            "DELETE", f"{API}/repos/{repo}/releases/assets/{asset_id}",
            token=token)
        return status in (204, 404)

    # -- patch-source repos ----------------------------------------------
    def repo_release(self, user: str, repo: str, tag: str):
        key = (user, repo, tag)
        if key in self._release_cache:
            return self._release_cache[key]
        rel = None
        if tag == "latest":
            rel = self.get_json(f"{API}/repos/{user}/{repo}/releases/latest")
            if rel is None:
                listing = self.get_json(f"{API}/repos/{user}/{repo}/releases?per_page=10")
                if isinstance(listing, list):
                    rel = next((r for r in listing if not r.get("draft")), None)
        elif tag in ("", "dev", "prerelease"):
            listing = self.get_json(f"{API}/repos/{user}/{repo}/releases?per_page=10")
            if isinstance(listing, list):
                cands = [r for r in listing if not r.get("draft")]
                if tag == "prerelease":
                    cands = [r for r in cands if r.get("prerelease")]
                elif tag == "dev":
                    cands = [r for r in cands if "dev" in (r.get("tag_name") or "").lower()]
                rel = cands[0] if cands else None
        else:
            rel = self.get_json(f"{API}/repos/{user}/{repo}/releases/tags/{tag}")
        self._release_cache[key] = rel
        return rel

    def default_branch_sha(self, user: str, repo: str) -> str:
        meta = self.get_json(f"{API}/repos/{user}/{repo}")
        branch = (meta or {}).get("default_branch") or "main"
        commit = self.get_json(f"{API}/repos/{user}/{repo}/commits/{branch}")
        return ((commit or {}).get("sha") or "")[:12]
