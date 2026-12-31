#!/usr/bin/env python3
"""Publish step: merge this run's builds into the cumulative manifest.

Runs as part of the single "publish" job, after the build matrix. The
build jobs already uploaded their APK + build record straight to the
public release; this script:

  1. Downloads the previous manifest + all build records from the
     release (the manifest asset has not been touched by this run, so
     there is no CDN freshness race to retry around — that whole loop
     from the old telegram job is gone).
  2. Works out which entries were actually rebuilt THIS run: planned
     by scripts/plan_builds.py AND their record asset was re-uploaded
     after the plan timestamp. Stale records from older runs and
     failed builds therefore never count as rebuilt.
  3. changed = rebuilt entries whose version is not older than the
     previous manifest. Patch-only updates (same app version, new
     patches) DO count and post; downgrades never do (a stale stock
     APK must not flip the channel backwards).
  4. Writes the cumulative manifest.json (embedding each entry's
     source_sig so tomorrow's planner can skip unchanged apps),
     body.txt, changed.json and prev-manifest.json for the workflow
     to upload, and downloads the changed APKs into release-apks/
     for scripts/telegram_post.py.

Env:
  PLAN_JSON      Output of the plan job (per-key decisions + sigs).
  RELEASES_REPO  Default "mewshiam/Auto-build".
  GITHUB_TOKEN   Read-only API token (rate limits).
  FORCE          "true" = changed includes downgrades (deliberate
                 repost; telegram_post.py still applies its guard
                 unless FORCE_POST=1).
  GITHUB_RUN_ID  Embedded in the manifest for traceability.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from plan_builds import GitHub, compare_versions, manifest_entries_by_key, normalize_version  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def rebuilt_keys(plan: dict, records: dict) -> list[str]:
    """Planned entries whose record asset was refreshed after planning.

    records: {key: {"record": {...}, "asset_updated_at": iso}}
    """
    ts = plan.get("timestamp") or ""
    out = []
    for key, decision in (plan.get("entries") or {}).items():
        if not decision.get("build"):
            continue
        rec = records.get(key)
        if rec and ts and (rec.get("asset_updated_at") or "") > ts:
            out.append(key)
    return sorted(out)


def _prev_entry(key: str, record: dict, prev_by_key: dict) -> dict:
    """Previous manifest entry for a rebuilt key.

    Falls back to the same app/arch under a different source (source
    switch changes the key; the old release is still the baseline).
    """
    if key in prev_by_key:
        return prev_by_key[key]
    app = record.get("app_name") or key.split("|")[0]
    arch = record.get("arch") or "universal"
    cands = [e for e in prev_by_key.values()
             if e.get("app_name") == app
             and (e.get("arch") or "universal") == arch]
    if not cands:
        return {}
    return max(cands, key=lambda e: normalize_version(
        e.get("resolved_version") or "0"))


def compute_changed(rebuilt: list[str], records: dict, prev_by_key: dict,
                    force: bool = False, plan: dict | None = None) -> list[str]:
    """Rebuilt entries that should post.

    Newer version: post. Same version: post ONLY for a known
    patch-only update (plan decision post_same_version, i.e. a
    recorded source_sig changed) or when forced -- a rebuild that
    merely verified an unsigned/previously-failed entry must not
    re-post the same version (dedup rule, run 69 fix). Downgrades
    never post unless forced.
    """
    decisions = (plan or {}).get("entries") or {}
    changed = []
    for key in rebuilt:
        rec = records[key]["record"]
        version = (rec.get("resolved_version") or "").strip()
        prev_version = (_prev_entry(key, rec, prev_by_key)
                        .get("resolved_version") or "").strip()
        cmp = compare_versions(version or "0", prev_version) if prev_version else 1
        if cmp > 0 or force:
            changed.append(key)
        elif cmp == 0 and (decisions.get(key) or {}).get("post_same_version"):
            changed.append(key)
    return sorted(changed)


def build_manifest(plan: dict, records: dict, prev_by_key: dict,
                   rebuilt: list[str], changed: list[str],
                   run_id: str) -> dict:
    """Cumulative manifest: prev entries overlaid with this run's rebuilds.

    - Rebuilt entries take the fresh record + the plan's source_sig,
      unless the fresh version is older than prev (downgrade guard:
      keep the higher entry untouched, including its old sig, so the
      planner retries when the stock source catches up).
    - Entries that lacked a source_sig and were verified current by
      the planner's migration rule get the current sig embedded, so
      migration completes in one publish instead of re-checking the
      published_at rule every day.
    - Everything else is carried over verbatim.
    """
    decisions = plan.get("entries") or {}
    by_key = {}
    rebuilt_set = set(rebuilt)
    for key, entry in prev_by_key.items():
        # On a full plan, seed only keys still in the current matrix:
        # entries for removed apps/sources (Hoo-era leftovers) must not
        # persist in the cumulative manifest forever. A single-app plan
        # (full=False) seeds everything, or it would drop the other apps.
        # Exception: after a source switch the old key is not in the
        # plan, but if the new key's build failed/not rebuilt, keep the
        # old entry (and its APK) instead of dropping + pruning it.
        if plan.get("full") and key not in decisions:
            same_app = [k for k in decisions
                        if k.split("|")[0] == entry.get("app_name")
                        and k.split("|")[-1] == (entry.get("arch") or "universal")]
            if not same_app or any(k in rebuilt_set for k in same_app):
                continue
        by_key[key] = {
            "key": key,
            "app_name": entry.get("app_name", ""),
            "source": entry.get("source", ""),
            "arch": entry.get("arch", "universal"),
            "apk": entry.get("apk", ""),
            "resolved_version": entry.get("resolved_version", ""),
        }
        if entry.get("source_sig"):
            by_key[key]["source_sig"] = entry["source_sig"]

    for key in rebuilt:
        rec = records[key]["record"]
        version = (rec.get("resolved_version") or "").strip()
        prev_version = (_prev_entry(key, rec, prev_by_key)
                        .get("resolved_version") or "").strip()
        if prev_version and compare_versions(version or "0", prev_version) < 0:
            continue  # downgrade guard
        by_key[key] = {
            "key": key,
            "app_name": rec.get("app_name", ""),
            "source": rec.get("source", ""),
            "arch": rec.get("arch", "universal"),
            "apk": rec.get("apk", ""),
            "resolved_version": version,
        }
        sig = (decisions.get(key) or {}).get("source_sig") or ""
        if sig:
            by_key[key]["source_sig"] = sig

    for key, entry in by_key.items():
        if entry.get("source_sig"):
            continue
        decision = decisions.get(key) or {}
        # Only stamp entries the planner actually evaluated and found
        # current (not planned for rebuild): their APK already contains
        # the current source release per the migration rule.
        if decision and not decision.get("build") and decision.get("source_sig"):
            entry["source_sig"] = decision["source_sig"]

    return {
        "entries": [by_key[k] for k in sorted(by_key)],
        "run_id": run_id,
        "changed": sorted(changed),
    }


KEEP_ASSETS = {"manifest.json", "body.txt", "prev-manifest.json"}


def stale_assets(assets: list[dict], manifest: dict) -> list[dict]:
    """Release assets the new manifest no longer references.

    - .apk files not in the manifest's apk set (superseded versions,
      removed apps) — these are the space hogs.
    - build-record .json assets (<app>__<source>__<arch>.json) whose
      key is not a manifest entry.
    Everything else is kept: manifest.json / body.txt /
    prev-manifest.json always, and any asset we cannot classify.
    Pure function; unit-tested with a mock asset list.
    """
    entries = manifest.get("entries") or []
    if isinstance(entries, dict):
        entries = [{"key": k, **(v or {})} for k, v in entries.items()]
    live_apks = {e.get("apk") for e in entries if e.get("apk")}
    live_keys = {e.get("key") for e in entries if e.get("key")}
    stale = []
    for asset in assets:
        name = asset.get("name") or ""
        if not name or name in KEEP_ASSETS:
            continue
        if name.endswith(".apk"):
            if name not in live_apks:
                stale.append(asset)
        elif name.endswith(".json") and "__" in name:
            parts = name[:-len(".json")].split("__")
            if len(parts) == 3 and "|".join(parts) not in live_keys:
                stale.append(asset)
    return stale


def prune_release_assets(gh: GitHub, repo: str, pat: str) -> int:
    """Delete stale assets from the 'latest' release. Returns count.

    Runs as a separate workflow step AFTER the new manifest is
    uploaded, so the manifest on the release is the authority. Only
    on a full plan (PLAN_JSON full=true): a single-app run's manifest
    still lists every app, but pruning then is unnecessary risk.
    Delete failures are warnings, never job failures.
    """
    plan = json.loads(os.environ.get("PLAN_JSON") or "{}")
    if not plan.get("full"):
        print("Prune skipped: not a full plan.")
        return 0
    if not pat:
        print("warning: no token; skipping asset prune.")
        return 0
    release = gh.ensure_release(repo, "")
    if release is None:
        print("warning: release 'latest' not found; skipping prune.")
        return 0
    assets = [a for a in release.get("assets") or []
              if isinstance(a, dict) and a.get("name")]
    manifest_asset = next(
        (a for a in assets if a["name"] == "manifest.json"), None)
    if manifest_asset is None:
        print("warning: no manifest.json on release; skipping prune.")
        return 0
    manifest = gh.download_json(manifest_asset["browser_download_url"])
    if not isinstance(manifest, dict) or "entries" not in manifest:
        print("warning: manifest malformed; skipping prune.")
        return 0
    deleted = 0
    for asset in stale_assets(assets, manifest):
        try:
            status, _ = gh._request(
                "DELETE",
                f"https://api.github.com/repos/{repo}"
                f"/releases/assets/{asset['id']}",
                token=pat)
            if status in (204, 404):
                print(f"Pruned stale asset {asset['name']}")
                deleted += 1
            else:
                print(f"warning: delete {asset['name']} -> HTTP {status}")
        except Exception as e:
            print(f"warning: delete {asset['name']} failed: {e}")
    print(f"Asset prune done: {deleted} deleted.")
    return deleted


def _download(url: str, dest: Path) -> None:
    req = urllib.request.Request(
        url, headers={"User-Agent": "auto-build-publish"})
    with urllib.request.urlopen(req, timeout=300) as resp, \
            dest.open("wb") as fh:
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            fh.write(chunk)


def main() -> int:
    plan = json.loads(os.environ.get("PLAN_JSON") or "{}")
    repo = os.environ.get("RELEASES_REPO",
                          "mewshiam/Auto-build").strip()
    force = os.environ.get("FORCE", "").strip().lower() == "true"
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    gh = GitHub(os.environ.get("GITHUB_TOKEN", "").strip())

    release = gh.ensure_release(repo, "")
    if release is None:
        print(f"Release 'latest' not found in {repo}; nothing to publish.")
        _write_outputs(False, 0)
        return 0
    assets = {a["name"]: a for a in release.get("assets") or []
              if isinstance(a, dict) and a.get("name")}

    # Previous manifest: untouched by this run, so a single fetch is
    # authoritative. Present-but-malformed fails loudly.
    prev_manifest = {"entries": []}
    if "manifest.json" in assets:
        prev_manifest = gh.download_json(
            assets["manifest.json"]["browser_download_url"])
        if not isinstance(prev_manifest, dict) or "entries" not in prev_manifest:
            raise SystemExit("Previous manifest.json is malformed; "
                             "refusing to publish over it.")
    prev_by_key = manifest_entries_by_key(prev_manifest)

    # Build records (tiny JSON assets named <app>__<source>__<arch>.json).
    records = {}
    records_dir = ROOT / "build_records"
    records_dir.mkdir(exist_ok=True)
    for name, asset in assets.items():
        if "__" not in name or not name.endswith(".json"):
            continue
        try:
            rec = gh.download_json(asset["browser_download_url"])
        except Exception as e:
            print(f"warning: could not download record {name}: {e}")
            continue
        if isinstance(rec, dict) and rec.get("key"):
            records[rec["key"]] = {
                "record": rec,
                "asset_updated_at": asset.get("updated_at") or "",
            }
            (records_dir / name).write_text(
                json.dumps(rec, indent=2), encoding="utf-8")
    print(f"Records on release: {len(records)}")

    rebuilt = rebuilt_keys(plan, records)
    changed = compute_changed(rebuilt, records, prev_by_key, force=force, plan=plan)
    print(f"Rebuilt this run: {rebuilt}")
    print(f"Changed (will post): {changed}")

    manifest = build_manifest(plan, records, prev_by_key, rebuilt,
                              changed, run_id)
    (ROOT / "manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8")
    (ROOT / "prev-manifest.json").write_text(
        json.dumps(prev_manifest, indent=2), encoding="utf-8")
    (ROOT / "changed.json").write_text(
        json.dumps(changed, indent=2), encoding="utf-8")

    by_key = {e["key"]: e for e in manifest["entries"]}
    lines = ["📦 بیلد جدید اپ‌های پچ‌شده", ""]
    for key in changed:
        e = by_key.get(key, {})
        lines.append(f"• {e.get('app_name', key)} ({e.get('arch', '')})"
                     f" — v{e.get('resolved_version') or '?'}")
    (ROOT / "body.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Download exactly the changed APKs for the Telegram step.
    apks_dir = ROOT / "release-apks"
    apks_dir.mkdir(exist_ok=True)
    for key in changed:
        apk = (records[key]["record"].get("apk") or "")
        asset = assets.get(apk)
        if not asset:
            print(f"warning: changed APK {apk} not on the release")
            continue
        print(f"Downloading {apk} for Telegram post...")
        _download(asset["browser_download_url"], apks_dir / apk)

    _write_outputs(bool(changed), len(changed), manifest_ready=True)
    return 0


def _write_outputs(published: bool, changed_count: int,
                   manifest_ready: bool = False) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if out_path:
        with open(out_path, "a", encoding="utf-8") as fh:
            fh.write(f"published={'true' if published else 'false'}\n")
            fh.write(f"changed_count={changed_count}\n")
            # The manifest must be uploaded even when nothing posts:
            # it carries the source_sigs stamped for successful
            # rebuilds. Without it, verify-rebuilds would repeat daily
            # and failed entries could not be distinguished.
            fh.write(f"manifest_ready={'true' if manifest_ready else 'false'}\n")


if __name__ == "__main__":
    if "--prune" in sys.argv[1:]:
        _gh = GitHub(os.environ.get("GITHUB_TOKEN", "").strip())
        prune_release_assets(
            _gh,
            os.environ.get("RELEASES_REPO",
                           "mewshiam/Auto-build").strip(),
            (os.environ.get("RELEASES_PAT", "").strip()
             or os.environ.get("GITHUB_TOKEN", "").strip()))
        sys.exit(0)
    sys.exit(main())
