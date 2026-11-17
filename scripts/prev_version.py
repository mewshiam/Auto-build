#!/usr/bin/env python3
"""Print the recorded resolved_version for one app|source|arch from a manifest.

Usage: prev_version.py <manifest.json> <app_name> <source> <arch>
Prints the version (or nothing) and always exits 0, so the workflow can use
it in a command substitution without failing the step when there is no
previous release yet. Handles both manifest shapes: {"entries": [...]} and
{"entries": {key: {...}}}.
"""
import json
import sys
from pathlib import Path


def previous_version(manifest_path: str, app_name: str, source: str, arch: str) -> str:
    try:
        data = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except Exception:
        return ""
    entries = data.get("entries", []) if isinstance(data, dict) else []
    key = f"{app_name}|{source}|{arch}"
    if isinstance(entries, dict):
        rec = entries.get(key) or {}
        return (rec.get("resolved_version") or "").strip()
    for rec in entries:
        if isinstance(rec, dict) and rec.get("key") == key:
            return (rec.get("resolved_version") or "").strip()
    return ""


def main() -> int:
    if len(sys.argv) != 5:
        return 0
    print(previous_version(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
