"""Manifest state model (schema v2) + v1 migration.

The manifest on the `latest` release is the ONLY record of what is
published and posted. Entries advance only on success:

  build ok -> asset uploaded -> manifest version/source_sig updated
           -> telegram ok    -> manifest posted_* updated

A failed step leaves the entry exactly as it was, so the planner
replans it next run. Idempotency key for posting is
(key, version, source_sig) vs (posted_version, posted_sig).
"""
from __future__ import annotations

from . import versions

SCHEMA = 2


def migrate(manifest: dict) -> dict:
    """Any historical manifest shape -> schema v2 dict.

    v1 entries ({key, app_name, source, arch, apk, resolved_version,
    source_sig?}) were all already posted to Telegram, so
    posted_version = resolved_version (never repost them);
    source_sig is carried over (usually "" = unverified).
    """
    raw = manifest.get("entries", []) if isinstance(manifest, dict) else []
    if isinstance(raw, dict):
        raw = [{"key": k, **(v or {})} for k, v in raw.items()]
    entries = []
    for e in raw:
        if not isinstance(e, dict) or not e.get("key"):
            continue
        version = (e.get("version") or e.get("resolved_version") or "").strip()
        entries.append({
            "key": e["key"],
            "app_name": e.get("app_name", ""),
            "source": e.get("source", ""),
            "arch": e.get("arch", "universal"),
            "version": version,
            "apk": e.get("apk", ""),
            "source_sig": e.get("source_sig", "") or "",
            "posted_version": (e.get("posted_version") or version).strip(),
            "posted_sig": e.get("posted_sig", "") or "",
            "posted_message_id": e.get("posted_message_id"),
            "updated_at": e.get("updated_at", ""),
        })
    return {"schema": SCHEMA, "run_id": str(manifest.get("run_id", "")),
            "entries": entries}


def by_key(manifest: dict) -> dict:
    return {e["key"]: e for e in manifest.get("entries", [])}


def baseline(entry_key: str, app: str, arch: str, entries: dict) -> dict | None:
    """Manifest entry acting as baseline for a desired entry.

    Exact key first; after a source switch the key changes, so fall
    back to the highest-version entry for the same app/arch.
    """
    if entry_key in entries:
        return entries[entry_key]
    cands = [e for e in entries.values()
             if e.get("app_name") == app
             and (e.get("arch") or "universal") == arch]
    if not cands:
        return None
    return max(cands, key=lambda e: versions.normalize(e.get("version") or "0"))


def needs_post(entry: dict) -> bool:
    """Published state is ahead of posted state (telegram retry)."""
    version, posted = entry.get("version", ""), entry.get("posted_version", "")
    if not version:
        return False
    if versions.compare(version, posted or "0") > 0:
        return True
    # Same version, known signature change since posting.
    return bool(version == posted and entry.get("source_sig")
                and entry.get("posted_sig")
                and entry["source_sig"] != entry["posted_sig"])
