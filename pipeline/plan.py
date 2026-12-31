#!/usr/bin/env python3
"""Planner: desired state (config + source signatures + recommended
versions) diffed against the manifest (actual state).

Outputs (GITHUB_OUTPUT): matrix (build entries), has_updates,
has_posts (post-only retries exist), plan (JSON decisions for publish).

Rules (REBUILD_PLAN.md): missing/changed source_sig, missing asset,
pinned/recommended drift, unknown signature (fail-safe, that source
only) => build. version > posted_version => post-only. Asset dates
are never evidence of currency. Unreadable manifest => fail loudly.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pipeline import state, versions  # noqa: E402
from pipeline.github_api import GitHub  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PLATFORMS = ("apkmirror", "apkpure", "uptodown", "aptoide",
             "github", "apkcombo", "apkfab", "codeberg")


# ---------------------------------------------------------------- config
def expand_matrix(patch_config: dict, arch_config: list) -> list[dict]:
    arches = {(e.get("app_name"), e.get("source")): e.get("arches") or ["universal"]
              for e in arch_config if isinstance(e, dict)}
    entries = []
    for p in patch_config.get("patch_list", []):
        app, source = p.get("app_name", ""), p.get("source", "")
        for arch in arches.get((app, source), ["universal"]):
            entries.append({"app_name": app, "source": source, "arch": arch})
    return entries


def load_app_config(app_name: str, root: Path = ROOT):
    for platform in PLATFORMS:
        fp = root / "apps" / platform / f"{app_name}.json"
        if fp.exists():
            try:
                return json.loads(fp.read_text(encoding="utf-8")), platform
            except Exception:
                continue
    return None, None


def load_source_entries(source: str, root: Path = ROOT):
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
        return [{"bundle_url": data["bundle_url"]}] if data.get("bundle_url") else None
    entries = []
    for entry in data if isinstance(data, list) else []:
        if isinstance(entry, dict) and entry.get("user") and entry.get("repo"):
            entries.append({"user": entry["user"], "repo": entry["repo"],
                            "tag": entry.get("tag") or "latest",
                            "provider": (entry.get("provider") or "github").lower()})
    return entries or None


# ------------------------------------------------------- source signature
def _is_cli_repo(repo: str) -> bool:
    # Patching CLI is tooling, declared in every source; including it
    # would rebuild all entries on every CLI release.
    return repo.lower().endswith("-cli")


def _release_sig_part(user, repo, rel) -> str:
    tag = rel.get("tag_name") or rel.get("name") or "?"
    published = rel.get("published_at") or rel.get("created_at") or "?"
    assets = []
    for a in rel.get("assets") or []:
        if isinstance(a, dict) and a.get("name"):
            token = a.get("digest") or f"{a.get('size', '')}@{a.get('updated_at', '')}"
            assets.append(f"{a['name']}:{token}")
    return f"{user}/{repo}@{tag}@{published}|{','.join(sorted(assets))}"


def source_signature(gh: GitHub, source: str, root: Path = ROOT):
    """Signature string, or None when undeterminable (fail-safe)."""
    entries = load_source_entries(source, root)
    if entries is None:
        return None
    parts = []
    for entry in entries:
        if entry.get("bundle_url"):
            parts.append(f"bundle:{entry['bundle_url']}")
            continue
        if entry.get("provider") != "github":
            return None
        user, repo, tag = entry["user"], entry["repo"], entry["tag"]
        if _is_cli_repo(repo):
            continue
        try:
            rel = gh.repo_release(user, repo, tag)
        except Exception:
            return None
        if rel:
            parts.append(_release_sig_part(user, repo, rel))
            continue
        try:
            sha = gh.default_branch_sha(user, repo)
        except Exception:
            sha = ""
        if not sha:
            return None
        parts.append(f"{user}/{repo}@sha:{sha}")
    return ";".join(parts) if parts else None


def pick_recommended_target(patches_json: dict, package_name: str) -> str:
    patches = patches_json.get("patches") if isinstance(patches_json, dict) else None
    if not isinstance(patches, list):
        return ""
    stable = []
    for patch in patches:
        if not isinstance(patch, dict):
            continue
        for pkg in patch.get("compatiblePackages") or []:
            if not isinstance(pkg, dict) or pkg.get("packageName") != package_name:
                continue
            for tgt in pkg.get("targets") or []:
                if isinstance(tgt, dict):
                    ver = (tgt.get("version") or "").strip()
                    if ver and tgt.get("isExperimental") is False:
                        stable.append(ver)
    return versions.highest(stable)


def recommended_version(gh: GitHub, app_name: str, source: str,
                        root: Path = ROOT) -> str:
    """Best-effort recommended version from patches-list (release asset
    or repo root). '' when unavailable; never blocks planning."""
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
            rel = None
        for a in (rel or {}).get("assets") or []:
            name = (a.get("name") or "").lower()
            if name.endswith(".json") and ("patch" in name or "list" in name):
                try:
                    ver = pick_recommended_target(
                        gh.download_json(a["browser_download_url"]), package)
                except Exception:
                    break
                if ver:
                    return ver
                break
        try:
            ver = pick_recommended_target(gh.download_json(
                f"https://raw.githubusercontent.com/{entry['user']}/"
                f"{entry['repo']}/HEAD/patches-list.json"), package)
            if ver:
                return ver
        except Exception:
            continue
    return ""


# ------------------------------------------------------------- decision
def decide(prev: dict | None, assets: dict, sig, pinned: str,
           recommended: str, forced: bool) -> tuple[bool, list[str]]:
    """(build?, reasons) — pure diff of desired vs manifest entry."""
    reasons = []
    if forced:
        reasons.append("forced")
    if prev is None:
        return True, reasons + ["no manifest entry"]
    published = prev.get("version", "")
    apk = prev.get("apk") or ""
    if not apk or apk not in assets:
        reasons.append("APK asset missing from release")
    if pinned and versions.compare(pinned, published or "0") != 0:
        reasons.append(f"pinned version {pinned} != published {published or '?'}")
    old_sig = prev.get("source_sig") or ""
    if sig is None:
        reasons.append("source signature unknown (fail-safe rebuild)")
    elif not old_sig:
        # Unverified: predates sig tracking or last build/publish
        # failed. Never infer currency from asset dates (run 69).
        reasons.append("no source_sig in manifest (unverified; rebuild to verify)")
    elif old_sig != sig:
        reasons.append("patch source changed")
    if recommended and versions.is_newer(recommended, published):
        reasons.append(f"recommended version {recommended} > published {published or '?'}")
    return bool(reasons), reasons


def plan(gh: GitHub, repo: str, token: str, app_input: str,
         force: bool, dry_run: bool, root: Path = ROOT) -> dict:
    patch_config = json.loads((root / "patch-config.json").read_text("utf-8"))
    arch_config = json.loads((root / "arch-config.json").read_text("utf-8"))
    entries = expand_matrix(patch_config, arch_config)
    if app_input:
        entries = [e for e in entries if e["app_name"] == app_input]
        if not entries:
            raise SystemExit(f"app '{app_input}' is not in patch-config.json")

    release = gh.latest_release(repo, "" if dry_run else token)
    if release is None:
        if not dry_run:
            raise SystemExit(f"Release 'latest' missing in {repo}; failing loudly.")
        manifest, assets = {"entries": []}, {}
    else:
        assets = {a["name"]: a for a in release.get("assets") or []
                  if isinstance(a, dict) and a.get("name")}
        if "manifest.json" not in assets:
            print("No manifest.json yet; planning a full build.")
            manifest = {"entries": []}
        else:
            raw = gh.download_json(assets["manifest.json"]["browser_download_url"])
            if not isinstance(raw, dict) or "entries" not in raw:
                raise SystemExit("manifest.json malformed; failing loudly "
                                 "instead of planning blind.")
            manifest = state.migrate(raw)
    entries_by_key = state.by_key(manifest)
    sigs = {s: source_signature(gh, s, root)
            for s in sorted({e["source"] for e in entries})}

    matrix, decisions = [], {}
    print(f"{'entry':45} {'build':5} reasons")
    for entry in entries:
        app, source, arch = entry["app_name"], entry["source"], entry["arch"]
        key = f"{app}|{source}|{arch}"
        config, _ = load_app_config(app, root)
        pinned = ((config or {}).get("version") or "").strip()
        sig = sigs[source]
        recommended = "" if pinned else recommended_version(gh, app, source, root)
        prev = state.baseline(key, app, arch, entries_by_key)
        forced = force or bool(app_input)
        build, reasons = decide(prev, assets, sig, pinned, recommended, forced)
        prev_version = (prev or {}).get("version", "")
        old_sig = (prev or {}).get("source_sig") or ""
        post_only = bool(not build and prev and prev.get("key") == key
                         and state.needs_post(prev)
                         and (prev.get("apk") or "") in assets)
        decisions[key] = {
            "build": build, "reasons": reasons, "source_sig": sig or "",
            "prev_version": prev_version,
            # Same-version post only for a KNOWN sig change / forced.
            "post_same_version": bool(forced or (old_sig and sig and old_sig != sig)),
            "post_only": post_only,
        }
        print(f"{key:45} {'YES' if build else 'no':5} "
              f"{'; '.join(reasons) if reasons else ('post-only retry' if post_only else 'up to date')}")
        if build:
            matrix.append({**entry, "prev_version": prev_version,
                           "allow_same_version": True})
    return {
        "matrix": matrix,
        "has_updates": bool(matrix),
        "has_posts": any(d["post_only"] for d in decisions.values()),
        "plan": {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "full": not app_input,
            "entries": decisions,
        },
    }


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    result = plan(
        GitHub(token),
        repo=os.environ.get("RELEASES_REPO", "mewshiam/Auto-build").strip(),
        token=token,
        app_input=os.environ.get("APP_INPUT", "").strip(),
        force=os.environ.get("FORCE", "").strip().lower() == "true",
        dry_run=os.environ.get("DRY_RUN", "").strip() == "1",
    )
    print(f"\nPlanned builds: {len(result['matrix'])}; "
          f"post-only retries: {result['has_posts']}")
    out = os.environ.get("GITHUB_OUTPUT", "").strip()
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"matrix={json.dumps(result['matrix'])}\n")
            fh.write(f"has_updates={'true' if result['has_updates'] else 'false'}\n")
            fh.write(f"has_posts={'true' if result['has_posts'] else 'false'}\n")
            fh.write(f"plan={json.dumps(result['plan'])}\n")
    else:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
