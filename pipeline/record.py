#!/usr/bin/env python3
"""Build-job record writer: build_records/<app>__<source>__<arch>.json
{key, app_name, source, arch, apk, resolved_version}. Publish merges
records whose asset was uploaded after the plan timestamp."""
import json
import os
import re
import sys
from pathlib import Path

VERSION_RE = re.compile(r"-v(\d+\.\d[\w.+\-() ]*)$")


def extract_version(apk_name: str) -> str:
    stem = apk_name[:-4] if apk_name.lower().endswith(".apk") else apk_name
    matches = list(VERSION_RE.finditer(stem))
    return matches[-1].group(1).strip() if matches else ""


def main() -> int:
    app = os.environ.get("APP_NAME", "").strip()
    source = os.environ.get("SOURCE", "").strip()
    arch = os.environ.get("ARCH", "").strip() or "universal"
    apk_name = Path(os.environ.get("APK_PATH", "")).name
    if not app or not source or not apk_name:
        print("APP_NAME/SOURCE/APK_PATH missing; skipping record")
        return 0
    record = {"key": f"{app}|{source}|{arch}", "app_name": app,
              "source": source, "arch": arch, "apk": apk_name,
              "resolved_version": extract_version(apk_name)}
    out_dir = Path("build_records")
    out_dir.mkdir(exist_ok=True)
    fp = out_dir / f"{app}__{source}__{arch}.json"
    fp.write_text(json.dumps(record, indent=2), encoding="utf-8")
    print(f"Recorded {fp}: {record}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
