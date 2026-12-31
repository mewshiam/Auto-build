#!/usr/bin/env python3
"""Publish: merge this run's builds into the manifest, post to
Telegram, finalize posted state per app, prune stale assets.

Transactional per app (REBUILD_PLAN.md):
  rebuilt record (fresh) -> manifest version/source_sig advance
  -> manifest uploaded -> telegram post -> posted_* advance
  -> manifest re-uploaded immediately.
Any failure leaves that app at its previous state / post-pending,
retryable next run, never duplicated (idempotency key
(key, version, source_sig) vs (posted_version, posted_sig)).

Env: PLAN_JSON, RELEASES_REPO, GITHUB_TOKEN (contents:write),
TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, GITHUB_RUN_ID, FORCE.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pipeline import state, telegram, versions  # noqa: E402
from pipeline.github_api import GitHub  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
KEEP_ASSETS = {"manifest.json", "body.txt", "prev-manifest.json"}


def rebuilt_keys(plan: dict, records: dict) -> list[str]:
    ts = plan.get("timestamp") or ""
    out = []
    for key, decision in (plan.get("entries") or {}).items():
        if not decision.get("build"):
            continue
        rec = records.get(key)
        if rec and ts and (rec.get("asset_updated_at") or "") > ts:
            out.append(key)
    return sorted(out)


def merge(plan: dict, records: dict, manifest: dict,
          rebuilt: list[str], force: bool = False) -> tuple[dict, list[str]]:
    """Advance manifest entries for successful rebuilds.

    Returns (new_manifest, keys_to_post). Downgrade rebuilds do not
    advance state. Entries not rebuilt carry over verbatim (failed
    builds retry next run); on a full plan, entries for removed
    apps/sources drop out — except an old-source entry whose
    replacement build did not succeed (kept with its APK).
    """
    decisions = plan.get("entries") or {}
    prev = state.by_key(manifest)
    rebuilt_set = set(rebuilt)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entries: dict[str, dict] = {}

    for key, entry in prev.items():
        if plan.get("full") and key not in decisions:
            same_app = [k for k in decisions
                        if k.split("|")[0] == entry.get("app_name")
                        and k.split("|")[-1] == (entry.get("arch") or "universal")]
            if not same_app or any(k in rebuilt_set for k in same_app):
                continue
        entries[key] = dict(entry)

    to_post = []
    for key in rebuilt:
        rec = records[key]["record"]
        version = (rec.get("resolved_version") or "").strip()
        base = state.baseline(key, rec.get("app_name", ""),
                              rec.get("arch", "universal"), prev) or {}
        prev_version = base.get("version", "")
        if prev_version and versions.compare(version or "0", prev_version) < 0 \
                and not force:
            print(f"{key}: rebuilt v{version} is a downgrade of "
                  f"v{prev_version}; state unchanged")
            continue
        decision = decisions.get(key) or {}
        entry = {
            "key": key, "app_name": rec.get("app_name", ""),
            "source": rec.get("source", ""),
            "arch": rec.get("arch", "universal"),
            "version": version, "apk": rec.get("apk", ""),
            "source_sig": decision.get("source_sig") or "",
            "posted_version": base.get("posted_version", ""),
            "posted_sig": base.get("posted_sig", ""),
            "posted_message_id": base.get("posted_message_id"),
            "updated_at": now,
        }
        entries[key] = entry
        # Post iff genuinely new: newer than posted, or same version
        # with a known sig change (post_same_version from planner).
        posted = entry["posted_version"]
        if force or not posted or versions.compare(version, posted) > 0:
            to_post.append(key)
        elif version == posted and decision.get("post_same_version") \
                and entry["source_sig"] != entry["posted_sig"]:
            to_post.append(key)

    # Post-only retries (telegram failed in an earlier run).
    for key, decision in decisions.items():
        if decision.get("post_only") and key in entries \
                and state.needs_post(entries[key]) and key not in to_post:
            to_post.append(key)

    new_manifest = {"schema": state.SCHEMA,
                    "run_id": os.environ.get("GITHUB_RUN_ID", ""),
                    "entries": [entries[k] for k in sorted(entries)]}
    return new_manifest, sorted(to_post)


def stale_assets(assets: list[dict], manifest: dict) -> list[dict]:
    live_apks = {e.get("apk") for e in manifest["entries"] if e.get("apk")}
    live_keys = {e.get("key") for e in manifest["entries"]}
    stale = []
    for asset in assets:
        name = asset.get("name") or ""
        if not name or name in KEEP_ASSETS:
            continue
        if name.endswith(".apk"):
            if name not in live_apks:
                stale.append(asset)
        elif name.endswith(".json") and "__" in name:
            parts = name[:-5].split("__")
            if len(parts) == 3 and "|".join(parts) not in live_keys:
                stale.append(asset)
    return stale


def main() -> int:
    plan = json.loads(os.environ.get("PLAN_JSON") or "{}")
    repo = os.environ.get("RELEASES_REPO", "mewshiam/Auto-build").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    force = os.environ.get("FORCE", "").strip().lower() == "true"
    gh = GitHub(token)

    release = gh.latest_release(repo, token)
    if release is None:
        print(f"Release 'latest' not found in {repo}; nothing to publish.")
        return 0
    assets = {a["name"]: a for a in release.get("assets") or []
              if isinstance(a, dict) and a.get("name")}

    manifest = {"entries": []}
    if "manifest.json" in assets:
        raw = gh.download_json(assets["manifest.json"]["browser_download_url"])
        if not isinstance(raw, dict) or "entries" not in raw:
            raise SystemExit("manifest.json malformed; refusing to publish over it.")
        manifest = state.migrate(raw)

    records = {}
    for name, asset in assets.items():
        if "__" not in name or not name.endswith(".json"):
            continue
        try:
            rec = gh.download_json(asset["browser_download_url"])
        except Exception as e:
            print(f"warning: record {name} unreadable: {e}")
            continue
        if isinstance(rec, dict) and rec.get("key"):
            records[rec["key"]] = {"record": rec,
                                   "asset_updated_at": asset.get("updated_at") or ""}
    rebuilt = rebuilt_keys(plan, records)
    print(f"Rebuilt this run: {rebuilt}")
    new_manifest, to_post = merge(plan, records, manifest, rebuilt, force)
    print(f"To post: {to_post}")

    def upload_manifest(m: dict) -> None:
        gh.replace_asset(repo, release, "manifest.json",
                         (json.dumps(m, indent=2) + "\n").encode(), token)
        # Refresh asset list so later replaces/prune see current ids.
        fresh = gh.latest_release(repo)
        if fresh:
            release.clear()
            release.update(fresh)
            assets.clear()
            assets.update({a["name"]: a for a in release.get("assets") or []
                           if isinstance(a, dict) and a.get("name")})

    # State first: published versions/sigs are durable before posting.
    upload_manifest(new_manifest)
    print("Manifest uploaded (schema v2).")

    bot = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    entries = state.by_key(new_manifest)
    failures = 0
    for key in to_post:
        entry = entries[key]
        if not bot or not chat:
            print(f"{key}: telegram not configured; left post-pending")
            failures += 1
            continue
        asset = assets.get(entry["apk"])
        if asset is None:
            print(f"{key}: APK asset {entry['apk']} missing; left post-pending")
            failures += 1
            continue
        url = asset["browser_download_url"]
        apk_bytes = None
        if (asset.get("size") or 0) <= telegram.MAX_DOCUMENT_BYTES:
            apk_bytes = gh.download_bytes(url)
        message_id = telegram.post_app(bot, chat, entry, apk_bytes, url)
        if message_id is None:
            failures += 1
            continue  # posted_* untouched -> post-only retry next run
        entry["posted_version"] = entry["version"]
        entry["posted_sig"] = entry["source_sig"]
        entry["posted_message_id"] = message_id
        new_manifest["entries"] = [entries[k] for k in sorted(entries)]
        upload_manifest(new_manifest)  # finalize immediately per app
        print(f"{key}: posted v{entry['version']} (message {message_id})")

    if plan.get("full"):
        for asset in stale_assets(list(assets.values()), new_manifest):
            if gh.delete_asset(repo, asset["id"], token):
                print(f"Pruned stale asset {asset['name']}")
            else:
                print(f"warning: prune {asset['name']} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
