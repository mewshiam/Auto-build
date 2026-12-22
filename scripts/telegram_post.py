#!/usr/bin/env python3
"""Post newly built patched APKs to a Telegram channel.

Runs at the end of the patch.yml workflow, after the GitHub Release
(tag "latest") on the PUBLIC releases repo has been updated.

For each *.apk in APKS_DIR:
  - Parse app / arch / version from the filename (same rightmost "-v"
    logic as scripts/record_build.py).
  - Skip it if the previous release manifest already has the same
    app|source|arch key at the same version (no daily spam), or at a
    NEWER version (a downgrade — the download source served a stale
    older APK; posting it would flip the channel backwards and make
    the next run re-post the newer version as a duplicate), unless
    FORCE_POST=1.
  - Extract the app icon from the APK with aapt2 and convert it to a
    small JPEG thumbnail with Pillow when available.
  - Build a Persian caption: display name, version, patch date (Shamsi,
    Asia/Tehran), enabled patches, download link.
  - APK <= 50 MB  -> sendDocument (APK file + icon thumbnail + caption).
  - APK > 50 MB   -> sendPhoto (icon + caption + release link), or
                     sendMessage (caption + link) when no icon is available.
    (Telegram Bot API refuses documents larger than 50 MB.)

Download links always point at the PUBLIC releases repo
(RELEASES_REPO), never at the private build repo, so channel
subscribers can download without any repo access.

Env:
  TELEGRAM_BOT_TOKEN   Bot token (GitHub secret). Never printed.
  TELEGRAM_CHAT_ID     Channel id (e.g. -100...) or @username.
  RELEASES_REPO        Public repo holding the release APKs.
                       Default "mewshiam/Auto-build-releases".
  GITHUB_TOKEN         Optional token for the previous-manifest API
                       fetch (sent as an Authorization header). Not
                       needed on a public repo; never printed.
  RELEASE_TAG          Default "latest".
  APKS_DIR             Default "release-apks".
  RECORDS_DIR          Default "build_records" (build records mapping
                       apk filename -> app/source/arch/version).
  PREV_MANIFEST_PATH   Optional path to the previous manifest.json
                       (saved by the release job before updating the
                       release). When set, the GitHub API is not used.
  FORCE_POST           "1" = post every APK even if unchanged.
  CHANGED_KEYS_FILE    Optional JSON list of app|source|arch keys to
                       post (written by scripts/publish_release.py).
                       When set, only those records post; a same-version
                       patch-only update posts, a downgrade still does
                       not (unless FORCE_POST=1).
  DRY_RUN              "1" = print the captions that would be posted
                       and exit 0 without any network call.

Exit codes: 0 ok (or skipped: missing token/chat id, nothing new),
1 if any Telegram send failed.
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

MAX_DOCUMENT_BYTES = 50 * 1024 * 1024  # Telegram Bot API sendDocument limit
TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
CAPTION_LIMIT = 1024

# Same version-extraction logic as scripts/record_build.py: the version
# marker is the rightmost "-v" immediately followed by a dotted version.
# The dotted shape is what excludes arch tokens like "arm64-v8a".
VERSION_RE = re.compile(r"-v(\d+\.\d[\w.+\-() ]*)$")
KNOWN_ARCHES = ("arm64-v8a", "armeabi-v7a", "x86_64", "x86", "universal")


def _normalize_version(version: str) -> list[int]:
    """Dotted-numeric version as a comparable list, mirroring
    src/utils.py normalize_version (this script runs standalone)."""
    parts = []
    for part in version.split("."):
        match = re.match(r"(\d+)", part)
        parts.append(int(match.group(1)) if match else 0)
    build_match = re.search(r"build\s+(\d+)", version, re.IGNORECASE)
    if build_match:
        parts.append(int(build_match.group(1)))
    paren_match = re.search(r"\((\d+)\)$", version)
    if paren_match:
        parts.append(int(paren_match.group(1)))
    return parts


def _compare_versions(version: str, prev_version: str) -> int:
    """-1 if version < prev, 0 if equal, 1 if newer (zero-padded)."""
    a = _normalize_version(version)
    b = _normalize_version(prev_version)
    width = max(len(a), len(b))
    a = a + [0] * (width - len(a))
    b = b + [0] * (width - len(b))
    return (a > b) - (a < b)
FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

DISPLAY_NAMES = {
    "youtube": "YouTube",
    "youtube-music": "YouTube Music",
    "spotify": "Spotify",
    "soundcloud": "SoundCloud",
    "instagram": "Instagram",
    "tiktok": "TikTok",
    "x": "X",
    "threads": "Threads",
    "facebook": "Facebook",
    "pinterest": "Pinterest",
    "telegram": "Telegram",
    "google-photos": "Google Photos",
    "lightroom": "Lightroom",
    "camscanner": "CamScanner",
    "duolingo": "Duolingo",
    "prime-video": "Prime Video",
    "disney-plus": "Disney+",
    "gboard": "Gboard",
    "google-maps": "Google Maps",
    "proton-vpn": "Proton VPN",
    "windscribe": "Windscribe",
    "wps-office": "WPS Office",
    "rar": "RAR",
    "xodo": "Xodo",
    "fotmob": "FotMob",
    "sofascore": "Sofascore",
    "discord": "Discord",
    "twitch": "Twitch",
    "truecaller": "Truecaller",
}


def fa_digits(value) -> str:
    return str(value).translate(FA_DIGITS)


def patch_date_shamsi() -> str:
    """Today's date in Shamsi (Jalali), Asia/Tehran. Falls back to Gregorian."""
    now = datetime.now(ZoneInfo("Asia/Tehran"))
    try:
        import jdatetime

        jd = jdatetime.date.fromgregorian(day=now.day, month=now.month, year=now.year)
        months = [
            "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
            "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
        ]
        return f"{fa_digits(jd.day)} {months[jd.month - 1]} {fa_digits(jd.year)}"
    except Exception:
        return now.strftime("%Y-%m-%d")


def extract_version(apk_name: str) -> str:
    stem = apk_name[:-4] if apk_name.lower().endswith(".apk") else apk_name
    matches = list(VERSION_RE.finditer(stem))
    return matches[-1].group(1).strip() if matches else ""


def parse_filename(apk_name: str):
    """Best-effort (app, source, arch, version) from an APK filename of the
    form {app}-{arch}-{source}-v{version}.apk. Used only when no build
    record exists for the file."""
    stem = apk_name[:-4] if apk_name.lower().endswith(".apk") else apk_name
    version = extract_version(apk_name)
    arch = "universal"
    app = stem
    source = ""
    for token in KNOWN_ARCHES:
        marker = f"-{token}-"
        if marker in stem:
            arch = token
            head, _, tail = stem.partition(marker)
            app = head
            # tail is "{source}-v{version}"; strip the version marker
            source = VERSION_RE.sub("", tail).rstrip("-")
            break
    return app, source, arch, version


def load_records(records_dir: Path):
    """Map apk filename -> record dict from build_records/*.json."""
    by_apk = {}
    if not records_dir.is_dir():
        return by_apk
    for f in sorted(records_dir.glob("*.json")):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"  warning: skipping bad record {f}: {e}")
            continue
        apk = rec.get("apk", "")
        if apk:
            by_apk[apk] = rec
    return by_apk


def load_prev_manifest(path: Path | None, repo: str, tag: str, gh_token: str = ""):
    """Return {key: version} from the previous release manifest.

    Prefers a local file (saved by the release job before it updated the
    release); otherwise fetches manifest.json from the release tag via the
    public GitHub API. Any failure -> empty dict (post everything).
    Accepts both manifest shapes: {"entries": [...]} and {"entries": {...}}.
    """
    data = None
    if path is not None and path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            print(f"Previous manifest loaded from {path}")
        except Exception as e:
            print(f"  warning: could not read previous manifest {path}: {e}")
    elif repo:
        try:
            headers = {}
            if gh_token:
                headers["Authorization"] = f"Bearer {gh_token}"
            rel = requests.get(
                f"https://api.github.com/repos/{repo}/releases/tags/{tag}",
                headers=headers,
                timeout=30,
            )
            if rel.status_code == 200:
                assets = rel.json().get("assets", [])
                url = next(
                    (a.get("browser_download_url") for a in assets
                     if a.get("name") == "manifest.json"),
                    None,
                )
                if url:
                    resp = requests.get(url, timeout=60)
                    if resp.status_code == 200:
                        data = resp.json()
                        print("Previous manifest fetched from GitHub release")
        except Exception as e:
            print(f"  warning: could not fetch previous manifest: {e}")
    if not data:
        return {}
    entries = data.get("entries", [])
    out = {}
    if isinstance(entries, dict):
        # Upstream merge_manifest.py shape: {"entries": {key: {...}}};
        # the key is the dict key, not a field inside the entry.
        for key, entry in entries.items():
            version = entry.get("resolved_version") or entry.get("built_version") or ""
            out[key] = version
        return out
    for entry in entries:
        key = entry.get("key", "")
        version = entry.get("resolved_version") or entry.get("built_version") or ""
        if key:
            out[key] = version
    return out


def load_changed_keys(path: str):
    """Set of app|source|arch keys from CHANGED_KEYS_FILE, or None.

    None means the env var is unset (legacy behavior: post everything
    in APKS_DIR that is newer than the previous manifest). A set --
    including an empty one -- means post exactly those keys.
    """
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as e:
        print(f"  warning: could not read CHANGED_KEYS_FILE {path}: {e}")
        return set()
    if isinstance(data, list):
        return {str(k) for k in data}
    return set()


def should_post(key: str, version: str, prev: dict, force: bool,
                changed_keys) -> tuple[bool, str]:
    """(post?, skip-reason) for one APK.

    With changed_keys set (publish job decided what changed), only
    those keys post; same-version patch-only updates are allowed,
    downgrades are not. Without it, the legacy rule applies: post
    only strictly newer than the previous manifest.
    """
    if changed_keys is not None and key not in changed_keys:
        return False, "not in changed keys"
    if not force and key in prev and prev[key] and version:
        cmp = _compare_versions(version, prev[key])
        if changed_keys is not None:
            if cmp < 0:
                return False, f"downgrade (previous v{prev[key]})"
        elif cmp <= 0:
            why = "older than the released version" if cmp < 0 else "already posted"
            return False, f"{why} (previous v{prev[key]})"
    return True, ""


def find_aapt2():
    """Locate aapt2: PATH first, then next to apksigner (same build-tools
    directory), then the usual Android SDK roots."""
    p = shutil.which("aapt2")
    if p:
        return p
    candidates = []
    try:
        from src.utils import find_apksigner

        signer = find_apksigner()
        if signer:
            candidates.append(Path(signer).parent / "aapt2")
    except Exception:
        pass
    for root in ("/usr/local/lib/android/sdk",
                 os.environ.get("ANDROID_HOME"),
                 os.environ.get("ANDROID_SDK_ROOT")):
        if not root:
            continue
        bt = Path(root) / "build-tools"
        if bt.is_dir():
            for version_dir in sorted(bt.iterdir(), reverse=True):
                candidates.append(version_dir / "aapt2")
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def extract_icon(apk_path: Path):
    """Return (png_bytes, mime) of the app icon from the APK, or (None, None).

    Uses aapt2 dump badging to find the highest-density application-icon
    entry, then reads it out of the APK zip.
    """
    aapt2 = find_aapt2()
    if not aapt2:
        print("  no aapt2 found; skipping icon extraction")
        return None, None
    try:
        proc = subprocess.run(
            [aapt2, "dump", "badging", str(apk_path)],
            capture_output=True, text=True, timeout=120,
        )
    except Exception as e:
        print(f"  aapt2 failed: {e}")
        return None, None
    icons = re.findall(r"application-icon(?:-(\d+))?:'([^']+)'", proc.stdout)
    if not icons:
        print("  no application-icon entry in badging output")
        return None, None
    # Highest density wins; plain "application-icon:" has density 0.
    icons.sort(key=lambda item: int(item[0] or 0))
    icon_path = icons[-1][1]
    try:
        with zipfile.ZipFile(apk_path) as zf:
            data = zf.read(icon_path)
    except Exception as e:
        print(f"  could not read icon {icon_path} from APK: {e}")
        return None, None
    return data, "image/png"


def icon_to_jpeg(png_bytes: bytes):
    """Convert icon PNG bytes to a small JPEG (max 320px, <= 200 KB) for the
    sendDocument thumbnail. Returns bytes, or None when Pillow is missing
    or conversion fails (caller then skips the thumbnail)."""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
        background = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(background, img).convert("RGB")
        for quality, max_px in ((85, 320), (70, 320), (60, 256), (50, 192)):
            candidate = img.copy()
            candidate.thumbnail((max_px, max_px))
            buf = io.BytesIO()
            candidate.save(buf, "JPEG", quality=quality)
            if buf.tell() <= 200 * 1024:
                return buf.getvalue()
        return buf.getvalue()
    except Exception as e:
        print(f"  icon JPEG conversion failed: {e}")
        return None


def repo_icon(app: str):
    """Play Store icon bundled in the repo (icons/<app>.png), used when the
    APK's own icon is not a usable image (e.g. adaptive-icon XML, which
    Pillow cannot read and Telegram rejects). Returns bytes or None."""
    path = Path("icons") / f"{app}.png"
    try:
        if path.is_file():
            return path.read_bytes()
    except Exception:
        pass
    return None


def enabled_patches(app: str, source: str):
    """'+' lines of patches/<app>-<source>.txt with {...} options stripped.
    Returns None when the file is missing (caller prints the default line)."""
    path = Path("patches") / f"{app}-{source}.txt"
    if not path.is_file():
        return None
    patches = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line.startswith("+"):
            continue
        name = line[1:].strip()
        if "{" in name:
            name = name.split("{", 1)[0].strip()
        if name:
            patches.append(name)
    return patches


def build_caption(app: str, source: str, version: str, date_str: str,
                  download_url: str, with_link: bool) -> str:
    display = DISPLAY_NAMES.get(app, app)
    patches = enabled_patches(app, source)
    lines = [
        f"📱 {display}",
        f"🔖 نسخه: {version or '?'}",
        f"📅 تاریخ پچ: {date_str}",
    ]
    if patches is None:
        lines.append("✨ پچ‌ها: پیش‌فرض")
    elif not patches:
        lines.append("✨ پچ‌ها: پیش‌فرض")
    else:
        shown = patches[:12]
        lines.append("✨ پچ‌های فعال:")
        lines.extend(f"• {p}" for p in shown)
        if len(patches) > len(shown):
            lines.append(f"… و {fa_digits(len(patches) - len(shown))} پچ دیگر")
    if with_link:
        lines.append(f"🔗 دانلود: {download_url}")
    caption = "\n".join(lines)
    # Telegram captions are limited to 1024 characters.
    if len(caption) > CAPTION_LIMIT:
        caption = caption[: CAPTION_LIMIT - 1].rstrip() + "…"
    return caption


def tg_post(token: str, method: str, files=None, data=None):
    """One Telegram Bot API call with a single retry on 429. Returns the
    parsed JSON response (or {} on transport failure). The token is never
    logged."""
    url = TELEGRAM_API.format(token=token, method=method)
    try:
        resp = requests.post(url, files=files, data=data, timeout=180)
    except Exception as e:
        print(f"  request to {method} failed: {e}")
        return {}
    if resp.status_code == 429:
        try:
            wait = int(resp.json().get("parameters", {}).get("retry_after", 5))
        except Exception:
            wait = 5
        wait = max(1, min(wait, 60))
        print(f"  rate limited on {method}; retrying after {wait}s")
        time.sleep(wait)
        try:
            resp = requests.post(url, files=files, data=data, timeout=180)
        except Exception as e:
            print(f"  retry of {method} failed: {e}")
            return {}
    try:
        return resp.json()
    except Exception:
        print(f"  {method} returned HTTP {resp.status_code} (unparsable body)")
        return {}


def main() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    releases_repo = os.environ.get("RELEASES_REPO", "mewshiam/Auto-build-releases").strip()
    if not releases_repo:
        releases_repo = "mewshiam/Auto-build-releases"
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    tag = os.environ.get("RELEASE_TAG", "latest").strip() or "latest"
    apks_dir = Path(os.environ.get("APKS_DIR", "release-apks"))
    records_dir = Path(os.environ.get("RECORDS_DIR", "build_records"))
    prev_path = os.environ.get("PREV_MANIFEST_PATH", "").strip()
    force = os.environ.get("FORCE_POST", "0").strip() == "1"
    dry_run = os.environ.get("DRY_RUN", "0").strip() == "1"
    changed_keys = load_changed_keys(
        os.environ.get("CHANGED_KEYS_FILE", "").strip())

    apks = sorted(apks_dir.rglob("*.apk")) if apks_dir.is_dir() else []
    if not apks:
        print(f"No APKs found in {apks_dir}; nothing to post.")
        return 0

    if dry_run:
        print(f"DRY RUN — {len(apks)} APK(s) found, no network calls.")
        date_str = patch_date_shamsi()
        for apk in apks:
            records = load_records(records_dir)
            rec = records.get(apk.name)
            if rec:
                app, source, arch = rec["app_name"], rec["source"], rec["arch"]
                version = rec.get("resolved_version") or extract_version(apk.name)
            else:
                app, source, arch, version = parse_filename(apk.name)
            url = f"https://github.com/{releases_repo}/releases/download/{tag}/{apk.name}"
            method = "sendDocument" if apk.stat().st_size <= MAX_DOCUMENT_BYTES else "sendPhoto"
            caption = build_caption(app, source, version, date_str, url,
                                    with_link=(method == "sendPhoto"))
            print(f"\n--- {apk.name} ({apk.stat().st_size // 1024} KB, {method}) ---")
            print(caption)
        return 0

    if not token or not chat_id:
        print("WARNING: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set; "
              "skipping Telegram posts (build is unaffected).")
        return 0

    prev = load_prev_manifest(
        Path(prev_path) if prev_path else None, releases_repo, tag,
        gh_token=gh_token)
    records = load_records(records_dir)
    date_str = patch_date_shamsi()
    posted, skipped, failed = 0, 0, 0

    for apk in apks:
        rec = records.get(apk.name)
        if rec:
            app = rec["app_name"]
            source = rec["source"]
            arch = rec["arch"]
            version = rec.get("resolved_version") or extract_version(apk.name)
            key = rec.get("key") or f"{app}|{source}|{arch}"
        else:
            app, source, arch, version = parse_filename(apk.name)
            key = f"{app}|{source}|{arch}"
        post, why = should_post(key, version, prev, force, changed_keys)
        if not post:
            print(f"Skipping {apk.name}: version {version} {why}.")
            skipped += 1
            continue

        size = apk.stat().st_size
        url = f"https://github.com/{releases_repo}/releases/download/{tag}/{apk.name}"
        icon_png, _ = extract_icon(apk)
        thumb_jpeg = icon_to_jpeg(icon_png) if icon_png else None
        if thumb_jpeg is None:
            # Adaptive-icon APKs (e.g. Morphe YouTube) expose only an XML
            # icon: fall back to the bundled Play Store icon.
            repo = repo_icon(app)
            if repo:
                thumb_jpeg = icon_to_jpeg(repo)

        if size <= MAX_DOCUMENT_BYTES:
            caption = build_caption(app, source, version, date_str, url,
                                    with_link=False)
            print(f"Posting {apk.name} as document ({size // 1024} KB)...")
            files = {
                "document": (apk.name, apk.open("rb"),
                             "application/vnd.android.package-archive"),
            }
            if thumb_jpeg:
                files["thumbnail"] = ("thumb.jpg", io.BytesIO(thumb_jpeg),
                                      "image/jpeg")
            result = tg_post(token, "sendDocument", files=files,
                             data={"chat_id": chat_id, "caption": caption})
            for f in files.values():
                try:
                    f[1].close()
                except Exception:
                    pass
        else:
            caption = build_caption(app, source, version, date_str, url,
                                    with_link=True)
            print(f"Posting {apk.name} as photo+link ({size // 1024} KB > 50 MB)...")
            if thumb_jpeg:
                result = tg_post(
                    token, "sendPhoto",
                    files={"photo": (f"{app}.jpg", io.BytesIO(thumb_jpeg), "image/jpeg")},
                    data={"chat_id": chat_id, "caption": caption},
                )
                if not result.get("ok"):
                    # The photo failed (e.g. Telegram rejected the image):
                    # never lose the post over it — send the text version.
                    print(f"  photo post failed ({result.get('description', 'unknown error')}); retrying as text message...")
                    result = tg_post(
                        token, "sendMessage",
                        data={"chat_id": chat_id, "text": caption},
                    )
            else:
                result = tg_post(
                    token, "sendMessage",
                    data={"chat_id": chat_id, "text": caption},
                )
        if result.get("ok"):
            print(f"  posted (message id {result.get('result', {}).get('message_id')})")
            posted += 1
        else:
            print(f"  FAILED to post {apk.name}: "
                  f"{result.get('description', 'unknown error')}")
            failed += 1

    print(f"Done: {posted} posted, {skipped} skipped (unchanged), {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
