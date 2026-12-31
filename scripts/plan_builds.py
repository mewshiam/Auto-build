#!/usr/bin/env python3
"""Plan which patched apps actually need rebuilding today.

Why this exists
---------------
The build repo is private, so GitHub Actions minutes come out of the
free included quota (2,000 min/month). The old workflow ran a full
matrix job for every app every day (checkout + Python + Java +
FlareSolverr + deps each) even when nothing had changed: ~90-105
job-minutes/day, which exhausted the quota and got every run blocked
at the setup jobs from 2026-12-09 (run 45) onward.

This planner runs as ONE cheap job (stdlib only, no pip installs, no
Java, no FlareSolverr) and decides per app|source|arch entry whether
a build is needed at all. On a no-change day the build matrix is
empty and the whole run costs ~1 minute.

Rebuild signals (any one triggers a build for that entry only):
  - forced run / explicit app input
  - no manifest entry yet, or the entry's APK asset is missing
  - the pinned config version differs from the released version
  - the patch source signature changed (new release of any repo in
    sources/<source>.json: tag, published_at, asset names/digests;
    default-branch SHA only as a fallback when a repo has no release)
  - the manifest entry has no source_sig (predates signature
    tracking, or its last planned build/publish never completed):
    currency cannot be proven, so rebuild to verify. Asset upload
    dates must NOT be used for this: re-uploading/migrating release
    assets refreshes updated_at and would falsely mark stale APKs
    current (run 69, 2026-12-31: only wps-office planned after the
    releases migration, five failed apps silently skipped). The
    signature is only stamped by publish after a successful rebuild,
    so a failed build is automatically replanned next run.
  - the patches-list recommended version is newer than the released
    version (new app version support without a source release bump
    is impossible, but this also catches pin/recommended drift)
  - the source signature could not be determined (fail-safe: rebuild
    only that source's apps, never everything)

A manifest fetch failure fails the job loudly: planning blind could
either rebuild+repost everything or silently skip real updates.

Outputs (GITHUB_OUTPUT): matrix (JSON list, possibly empty),
has_updates (true/false), plan (JSON with per-key decisions, reasons
and source signatures, consumed by scripts/publish_release.py).

Env:
  RELEASES_REPO  Public repo with the "latest" release.
                 Default "mewshiam/Auto-build".
  RELEASES_PAT   Token used only to create the release if missing
                 (falls back to GITHUB_TOKEN; releases live on this repo).
  GITHUB_TOKEN   Token for GitHub API rate limits (read-only use).
  APP_INPUT      Build only this app (forced), empty = all.
  FORCE          "true" = rebuild every considered entry.
  DRY_RUN        "1" = read-only: never create the release.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API = "https://api.github.com"
PLATFORMS = ("apkmirror", "apkpure", "uptodown", "aptoide",
             "github", "apkcombo", "apkfab", "codeberg")


# ---------------------------------------------------------------------------
# Version comparison (mirrors src/utils.py / scripts/telegram_post.py)
# ---------------------------------------------------------------------------
def normalize_version(version: str) -> list[int]:
    parts = []
    for part in str(version).split("."):
        m = re.match(r"(\d+)", part)
        parts.append(int(m.group(1)) if m else 0)
    m = re.search(r"build\s+(\d+)", str(version), re.IGNORECASE)
    if m:
        parts.append(int(m.group(1)))
    m = re.search(r"\((\d+)\)$", str(version))
    if m:
        parts.append(int(m.group(1)))
    return parts


def compare_versions(a: str, b: str) -> int:
    """-1 if a < b, 0 if equal, 1 if a > b (zero-padded)."""
    na, nb = normalize_version(a), normalize_version(b)
    width = max(len(na), len(nb))
    na += [0] * (width - len(na))
    nb += [0] * (width - len(nb))
    return (na > nb) - (na < nb)


def is_newer(candidate: str, reference: str) -> bool:
    if not candidate:
        return False
    if not reference:
        return True
    return compare_versions(candidate, reference) > 0


def highest_version(versions) -> str:
    best = ""
    for v in versions:
        if v and (not best or compare_versions(v, best) > 0):
            best = v
    return best


# ---------------------------------------------------------------------------
# Local config
# ---------------------------------------------------------------------------
def expand_matrix(patch_config: dict, arch_config: list) -> list[dict]:
    """patch-config.json x arch-config.json -> matrix entries.

    Identical expansion to the old workflow's jq: arch list comes from
    the arch-config entry matching BOTH app_name and source, defaulting
    to ["universal"].
    """
    arches = {(e.get("app_name"), e.get("source")): e.get("arches") or ["universal"]
              for e in arch_config if isinstance(e, dict)}
    entries = []
    for p in patch_config.get("patch_list", []):
        app, source = p.get("app_name", ""), p.get("source", "")
        for arch in arches.get((app, source), ["universal"]):
            entries.append({"app_name": app, "source": source, "arch": arch})
    return entries


def load_app_config(app_name: str, root: Path = ROOT):
    """First apps/<platform>/<app>.json that exists -> (config, platform)."""
    for platform in PLATFORMS:
        fp = root / "apps" / platform / f"{app_name}.json"
        if fp.exists():
            try:
                return json.loads(fp.read_text(encoding="utf-8")), platform
            except Exception:
                continue
    return None, None


def load_source_entries(source: str, root: Path = ROOT) -> list[dict] | None:
    """Repo entries declared in sources/<source>.json (metadata slot skipped).

    Returns None when the file is missing/unparseable (signature unknown).
    """
    src_file = root / "sources" / f"{source}.json"
    if not src_file.exists():
        for f in (root / "sources").glob("*.json"):
            if f.stem.lower() == source.lower():
                src_file = f
                break
    if not src_file.exists():
        return None
    try:
        data = json.loads(src_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    if isinstance(data, dict):
        # Bundle-format sources are not used by the current 14 apps; treat
        # the bundle URL itself as the identity so a URL change rebuilds.
        if data.get("bundle_url"):
            return [{"bundle_url": data["bundle_url"]}]
        return None
    entries = []
    for entry in data if isinstance(data, list) else []:
        if not isinstance(entry, dict):
            continue
        if entry.get("user") and entry.get("repo"):
            entries.append({
                "user": entry["user"],
                "repo": entry["repo"],
                "tag": entry.get("tag") or "latest",
                "provider": (entry.get("provider") or "github").lower(),
            })
    return entries or None


# ---------------------------------------------------------------------------
# GitHub API (stdlib, retries, token for rate limits)
# ---------------------------------------------------------------------------
class GitHub:
    def __init__(self, token: str = ""):
        self.token = token
        self._release_cache: dict = {}
        self._json_cache: dict = {}

    def _request(self, method: str, url: str, token: str = "",
                 payload: dict | None = None, timeout: int = 30):
        headers = {"Accept": "application/vnd.github+json",
                   "User-Agent": "auto-build-planner"}
        auth = token or self.token
        if auth:
            headers["Authorization"] = f"Bearer {auth}"
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        last_exc = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = resp.read().decode("utf-8", errors="ignore")
                    return resp.status, (json.loads(body) if body else None)
            except urllib.error.HTTPError as e:
                if e.code in (404, 422):
                    return e.code, None
                last_exc = e
                # 403/429 rate limit or 5xx: brief backoff, then retry.
                time.sleep(2 * (attempt + 1))
            except Exception as e:  # network hiccup
                last_exc = e
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"{method} {url} failed after retries: {last_exc}")

    def get_json(self, url: str):
        if url in self._json_cache:
            return self._json_cache[url]
        status, data = self._request("GET", url)
        result = data if status == 200 else None
        self._json_cache[url] = result
        return result

    def download_json(self, url: str):
        """Download a release asset and parse it as JSON (no auth needed)."""
        req = urllib.request.Request(
            url, headers={"User-Agent": "auto-build-planner"})
        last_exc = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except Exception as e:
                last_exc = e
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"download {url} failed after retries: {last_exc}")

    # -- releases ---------------------------------------------------------
    def ensure_release(self, repo: str, pat: str) -> dict | None:
        """Return the 'latest' release object, creating it if missing.

        Folds in the old ensure-release job. Returns None only when the
        release does not exist and cannot be created (no PAT / dry-run);
        the caller decides whether that is fatal.
        """
        status, data = self._request(
            "GET", f"{API}/repos/{repo}/releases/tags/latest")
        if status == 200 and data:
            return data
        if status != 404:
            raise RuntimeError(f"release lookup for {repo} returned HTTP {status}")
        if not pat:
            return None
        status, data = self._request(
            "POST", f"{API}/repos/{repo}/releases", token=pat,
            payload={"tag_name": "latest", "name": "Latest Patched Apps",
                     "body": "Patched Android apps built by Auto-build.",
                     "draft": False, "prerelease": False})
        if status in (201, 422):  # 422 = parallel creation race
            status, data = self._request(
                "GET", f"{API}/repos/{repo}/releases/tags/latest")
            if status == 200:
                return data
        raise RuntimeError(f"creating release 'latest' in {repo} failed "
                           f"(HTTP {status})")

    def repo_release(self, user: str, repo: str, tag: str) -> dict | None:
        """Resolve a repo's release for a tag ('latest' falls back to the
        most recent release of any kind, for prerelease-only repos)."""
        key = (user, repo, tag)
        if key in self._release_cache:
            return self._release_cache[key]
        rel = None
        if tag == "latest":
            rel = self.get_json(f"{API}/repos/{user}/{repo}/releases/latest")
            if rel is None:
                listing = self.get_json(
                    f"{API}/repos/{user}/{repo}/releases?per_page=10")
                if isinstance(listing, list):
                    rel = next((r for r in listing if not r.get("draft")), None)
        elif tag in ("", "dev", "prerelease"):
            listing = self.get_json(
                f"{API}/repos/{user}/{repo}/releases?per_page=10")
            if isinstance(listing, list):
                cands = [r for r in listing if not r.get("draft")]
                if tag == "prerelease":
                    cands = [r for r in cands if r.get("prerelease")]
                elif tag == "dev":
                    cands = [r for r in cands
                             if "dev" in (r.get("tag_name") or "").lower()]
                rel = cands[0] if cands else None
        else:
            rel = self.get_json(
                f"{API}/repos/{user}/{repo}/releases/tags/{tag}")
        self._release_cache[key] = rel
        return rel

    def default_branch_sha(self, user: str, repo: str) -> str:
        meta = self.get_json(f"{API}/repos/{user}/{repo}")
        branch = (meta or {}).get("default_branch") or "main"
        commit = self.get_json(f"{API}/repos/{user}/{repo}/commits/{branch}")
        sha = (commit or {}).get("sha") or ""
        return sha[:12]


# ---------------------------------------------------------------------------
# Source signatures + recommended versions
# ---------------------------------------------------------------------------
def _release_sig_part(user: str, repo: str, rel: dict) -> str:
    tag = rel.get("tag_name") or rel.get("name") or "?"
    published = rel.get("published_at") or rel.get("created_at") or "?"
    asset_parts = []
    for a in rel.get("assets") or []:
        if not isinstance(a, dict) or not a.get("name"):
            continue
        token = a.get("digest") or f"{a.get('size', '')}@{a.get('updated_at', '')}"
        asset_parts.append(f"{a['name']}:{token}")
    asset_parts.sort()
    return f"{user}/{repo}@{tag}@{published}|{','.join(asset_parts)}"


def _is_cli_repo(repo: str) -> bool:
    # The patching CLI (morphe-cli / revanced-cli) is tooling, not patch
    # content: it is declared in every source, so including it would make
    # every CLI release rebuild all 15 entries (~90 job-minutes) even
    # when no patch changed. A CLI update only matters when a patch
    # release needs it, and that release flips the signature itself.
    # The builder still downloads the latest CLI on every build.
    return repo.lower().endswith("-cli")


def source_signature(gh: GitHub, source: str, root: Path = ROOT):
    """(signature, latest_published_at) for a patch source.

    signature is None when it cannot be determined (unknown => caller
    rebuilds only this source's apps). latest_published_at is the newest
    release published_at across the source's repos (migration rule), or
    None when unknown / SHA-fallback.
    """
    entries = load_source_entries(source, root)
    if entries is None:
        return None, None
    parts = []
    published = []
    for entry in entries:
        if entry.get("bundle_url"):
            parts.append(f"bundle:{entry['bundle_url']}")
            continue
        if entry.get("provider") != "github":
            # Non-GitHub providers are not used by the current apps; mark
            # unknown rather than guessing an identity.
            return None, None
        user, repo, tag = entry["user"], entry["repo"], entry["tag"]
        if _is_cli_repo(repo):
            continue
        try:
            rel = gh.repo_release(user, repo, tag)
        except Exception:
            return None, None
        if rel:
            parts.append(_release_sig_part(user, repo, rel))
            pub = rel.get("published_at") or rel.get("created_at")
            if pub:
                published.append(pub)
            continue
        # No release object: fall back to the default-branch SHA so
        # upstream commits still flip the signature.
        try:
            sha = gh.default_branch_sha(user, repo)
        except Exception:
            sha = ""
        if not sha:
            return None, None
        parts.append(f"{user}/{repo}@sha:{sha}")
    if not parts:
        return None, None
    return ";".join(parts), (max(published) if published else None)


def pick_recommended_target(patches_json: dict, package_name: str) -> str:
    """Highest non-experimental target version for a package in a
    patches-list.json (mirrors the builder's CLI list-versions pick)."""
    patches = patches_json.get("patches") if isinstance(patches_json, dict) else None
    if not isinstance(patches, list):
        return ""
    stable = []
    for patch in patches:
        if not isinstance(patch, dict):
            continue
        for pkg in patch.get("compatiblePackages") or []:
            if not isinstance(pkg, dict):
                continue
            if (pkg.get("packageName") or "") != package_name:
                continue
            for tgt in pkg.get("targets") or []:
                if not isinstance(tgt, dict):
                    continue
                ver = (tgt.get("version") or "").strip()
                if ver and tgt.get("isExperimental") is False:
                    stable.append(ver)
    return highest_version(stable)


def recommended_version(gh: GitHub, app_name: str, source: str,
                        root: Path = ROOT) -> str:
    """Best-effort recommended app version from the source's patches-list
    asset. '' when unavailable (never blocks planning)."""
    config, _ = load_app_config(app_name, root)
    package = (config or {}).get("package") or ""
    entries = load_source_entries(source, root)
    if not package or not entries:
        return ""
    for entry in entries:
        if entry.get("provider") != "github" or not entry.get("user"):
            continue
        try:
            rel = gh.repo_release(entry["user"], entry["repo"], entry["tag"])
        except Exception:
            continue
        if not rel:
            continue
        for a in rel.get("assets") or []:
            name = (a.get("name") or "").lower()
            if name.endswith(".json") and ("patch" in name or "list" in name):
                try:
                    pj = gh.download_json(a["browser_download_url"])
                except Exception:
                    break
                ver = pick_recommended_target(pj, package)
                if ver:
                    return ver
                break
        # Many Morphe sources keep patches-list.json in the repo root
        # and publish only the .mpp as a release asset.
        try:
            pj = gh.download_json(
                f"https://raw.githubusercontent.com/"
                f"{entry['user']}/{entry['repo']}/HEAD/patches-list.json")
            ver = pick_recommended_target(pj, package)
            if ver:
                return ver
        except Exception:
            continue
    return ""


# ---------------------------------------------------------------------------
# Decision logic (pure; unit-tested with fixtures)
# ---------------------------------------------------------------------------
def decide_entry(entry: dict, manifest_entry: dict | None, assets: dict,
                 sig: str | None, published_at: str | None,
                 pinned_version: str, recommended: str,
                 forced: bool) -> tuple[bool, list[str]]:
    """(build?, reasons) for one matrix entry.

    assets: {asset_name: {"updated_at": iso, ...}} from the release.
    """
    reasons: list[str] = []
    if forced:
        reasons.append("forced")
    if manifest_entry is None:
        reasons.append("no manifest entry")
        return True, reasons
    apk = manifest_entry.get("apk") or ""
    resolved = (manifest_entry.get("resolved_version") or "").strip()
    if not apk or apk not in assets:
        reasons.append("APK asset missing from release")
    if pinned_version and compare_versions(pinned_version, resolved or "0") != 0:
        reasons.append(f"pinned version {pinned_version} != released {resolved or '?'}")
    old_sig = manifest_entry.get("source_sig") or ""
    if sig is None:
        reasons.append("source signature unknown (fail-safe rebuild)")
    elif old_sig:
        if old_sig != sig:
            reasons.append("patch source changed")
    else:
        # No recorded signature: the entry predates sig tracking or
        # its last planned build/publish never completed (failed
        # download/patch/upload). Never infer currency from asset
        # dates -- asset migration/re-upload refreshes updated_at
        # (run 69). Rebuild; publish stamps the sig only on success,
        # so failures keep being replanned until they succeed.
        reasons.append("no source_sig in manifest (unverified; "
                       "rebuild to verify)")
    if recommended and is_newer(recommended, resolved):
        reasons.append(f"recommended version {recommended} > released {resolved or '?'}")
    return bool(reasons), reasons


def manifest_entries_by_key(manifest: dict) -> dict:
    entries = manifest.get("entries", []) if isinstance(manifest, dict) else []
    if isinstance(entries, dict):
        out = {}
        for k, v in entries.items():
            if isinstance(v, dict):
                e = dict(v)
                e.setdefault("key", k)
                if not e.get("resolved_version"):
                    e["resolved_version"] = e.get("built_version") or ""
                out[k] = e
        return out
    return {e["key"]: e for e in entries
            if isinstance(e, dict) and e.get("key")}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def plan(gh: GitHub, releases_repo: str, releases_pat: str,
         app_input: str, force: bool, dry_run: bool,
         root: Path = ROOT) -> dict:
    patch_config = json.loads((root / "patch-config.json").read_text("utf-8"))
    arch_config = json.loads((root / "arch-config.json").read_text("utf-8"))
    entries = expand_matrix(patch_config, arch_config)
    if app_input:
        entries = [e for e in entries if e["app_name"] == app_input]
        if not entries:
            raise SystemExit(f"app '{app_input}' is not in patch-config.json")

    release = gh.ensure_release(releases_repo, "" if dry_run else releases_pat)
    if release is None:
        if dry_run:
            print("Release 'latest' does not exist yet (dry-run: not creating).")
            manifest, assets = {"entries": []}, {}
        else:
            raise SystemExit(
                f"Release 'latest' missing in {releases_repo} and no "
                "token to create it; failing loudly.")
    else:
        assets = {a["name"]: a for a in release.get("assets") or []
                  if isinstance(a, dict) and a.get("name")}
        manifest_asset = assets.get("manifest.json")
        if manifest_asset is None:
            print("No manifest.json on the release yet; planning a full build.")
            manifest = {"entries": []}
        else:
            # A present-but-unreadable manifest must fail loudly: planning
            # against an empty manifest would rebuild and re-post all.
            manifest = gh.download_json(manifest_asset["browser_download_url"])
            if not isinstance(manifest, dict) or "entries" not in manifest:
                raise SystemExit("manifest.json on the release is malformed; "
                                 "failing loudly instead of planning blind.")
    by_key = manifest_entries_by_key(manifest)

    # One signature probe per distinct source (morphe-cli is shared, and
    # the GitHub client caches per repo, so this is ~12-15 API calls).
    sources = sorted({e["source"] for e in entries})
    sigs = {}
    for source in sources:
        sigs[source] = source_signature(gh, source, root)

    matrix = []
    decisions = {}
    print(f"{'entry':45} {'build':5} reasons")
    for entry in entries:
        app, source, arch = entry["app_name"], entry["source"], entry["arch"]
        key = f"{app}|{source}|{arch}"
        config, _ = load_app_config(app, root)
        pinned = ((config or {}).get("version") or "").strip()
        sig, published_at = sigs[source]
        recommended = "" if pinned else recommended_version(gh, app, source, root)
        forced = force or bool(app_input)
        prev_entry = by_key.get(key)
        if prev_entry is None:
            # Source switch (e.g. wps-office ginDoki19 -> HaiGH-Space):
            # the key changes, but the previously released version of
            # the same app/arch is still the downgrade/dedup baseline.
            cands = [e for e in by_key.values()
                     if e.get("app_name") == app
                     and (e.get("arch") or "universal") == arch]
            if cands:
                prev_entry = max(
                    cands,
                    key=lambda e: normalize_version(
                        e.get("resolved_version") or "0"))
        build, reasons = decide_entry(
            entry, prev_entry, assets, sig, published_at,
            pinned, recommended, forced)
        prev_version = (prev_entry or {}).get("resolved_version") or ""
        old_sig = (prev_entry or {}).get("source_sig") or ""
        # Same-version rebuilds post only when a KNOWN signature
        # changed (genuine patch-only update) or forced. A rebuild
        # merely to verify an unsigned/failed entry must not re-post
        # the same version to Telegram (dedup rule).
        post_same = bool(forced or (old_sig and sig and old_sig != sig))
        decisions[key] = {
            "build": build,
            "reasons": reasons,
            "source_sig": sig or "",
            "prev_version": prev_version,
            "post_same_version": post_same,
        }
        print(f"{key:45} {'YES' if build else 'no':5} "
              f"{'; '.join(reasons) if reasons else 'up to date'}")
        if build:
            matrix.append({**entry, "prev_version": prev_version,
                           "allow_same_version": True})

    return {
        "matrix": matrix,
        "has_updates": bool(matrix),
        "plan": {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            # Full = plan covered the whole patch-config matrix (no
            # single-app input). Publish may only prune stale manifest
            # entries / release assets on a full plan; a single-app run
            # must never drop the other apps.
            "full": not app_input,
            "entries": decisions,
        },
    }


def main() -> int:
    gh = GitHub(os.environ.get("GITHUB_TOKEN", "").strip())
    result = plan(
        gh,
        releases_repo=os.environ.get(
            "RELEASES_REPO", "mewshiam/Auto-build").strip(),
        releases_pat=(os.environ.get("RELEASES_PAT", "").strip()
                      or os.environ.get("GITHUB_TOKEN", "").strip()),
        app_input=os.environ.get("APP_INPUT", "").strip(),
        force=os.environ.get("FORCE", "").strip().lower() == "true",
        dry_run=os.environ.get("DRY_RUN", "").strip() == "1",
    )
    print(f"\nPlanned builds: {len(result['matrix'])}")
    out_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if out_path:
        with open(out_path, "a", encoding="utf-8") as fh:
            fh.write(f"matrix={json.dumps(result['matrix'])}\n")
            fh.write(f"has_updates={'true' if result['has_updates'] else 'false'}\n")
            fh.write(f"plan={json.dumps(result['plan'])}\n")
    else:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
