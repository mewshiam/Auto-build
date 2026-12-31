"""Telegram posting: caption, icon, 50MB rule. Returns message_id.

Caption: display name, version, Shamsi patch date (Asia/Tehran),
enabled patch features, download link (photo/message form).
APK <= 50MB -> sendDocument; larger -> sendPhoto (repo icon) + link,
or sendMessage when no icon. Bot token is never logged.
"""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
CAPTION_LIMIT = 1024
ROOT = Path(__file__).resolve().parent.parent
FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

DISPLAY_NAMES = {
    "youtube": "YouTube", "youtube-music": "YouTube Music",
    "soundcloud": "SoundCloud", "instagram": "Instagram",
    "tiktok": "TikTok", "x": "X", "pinterest": "Pinterest",
    "telegram": "Telegram", "camscanner": "CamScanner",
    "duolingo": "Duolingo", "wps-office": "WPS Office",
    "discord": "Discord", "twitch": "Twitch", "truecaller": "Truecaller",
}


def fa_digits(value) -> str:
    return str(value).translate(FA_DIGITS)


def patch_date_shamsi() -> str:
    now = datetime.now(ZoneInfo("Asia/Tehran"))
    try:
        import jdatetime
        jd = jdatetime.date.fromgregorian(day=now.day, month=now.month,
                                          year=now.year)
        months = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
                  "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]
        return f"{fa_digits(jd.day)} {months[jd.month - 1]} {fa_digits(jd.year)}"
    except Exception:
        return now.strftime("%Y-%m-%d")


def enabled_patches(app: str, source: str, root: Path = ROOT):
    path = root / "patches" / f"{app}-{source}.txt"
    if not path.is_file():
        return None
    patches = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("+"):
            name = line[1:].strip().split("{")[0].strip()
            if name:
                patches.append(name)
    return patches


def build_caption(app, source, version, download_url, with_link,
                  date_str=None, root: Path = ROOT) -> str:
    patches = enabled_patches(app, source, root)
    lines = [f"📱 {DISPLAY_NAMES.get(app, app)}",
             f"🔖 نسخه: {version or '?'}",
             f"📅 تاریخ پچ: {date_str or patch_date_shamsi()}"]
    if patches:
        lines.append("✨ پچ‌های فعال:")
        lines.extend(f"• {p}" for p in patches[:12])
        if len(patches) > 12:
            lines.append(f"… و {fa_digits(len(patches) - 12)} پچ دیگر")
    else:
        lines.append("✨ پچ‌ها: پیش‌فرض")
    if with_link:
        lines.append(f"🔗 دانلود: {download_url}")
    caption = "\n".join(lines)
    if len(caption) > CAPTION_LIMIT:
        caption = caption[:CAPTION_LIMIT - 1].rstrip() + "…"
    return caption


def _call(token, method, files=None, data=None) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    for attempt in range(2):
        try:
            resp = requests.post(url, files=files, data=data, timeout=180)
        except Exception as e:
            print(f"  telegram {method} transport error: {e}")
            return {}
        if resp.status_code == 429 and attempt == 0:
            try:
                wait = int(resp.json().get("parameters", {}).get("retry_after", 5))
            except Exception:
                wait = 5
            time.sleep(max(1, min(wait, 60)))
            continue
        try:
            return resp.json()
        except Exception:
            print(f"  telegram {method}: HTTP {resp.status_code} (unparsable)")
            return {}
    return {}


def post_app(token, chat_id, entry: dict, apk_bytes: bytes | None,
             download_url: str, root: Path = ROOT):
    """Post one app. Returns message_id or None on failure."""
    app, source, version = entry["app_name"], entry["source"], entry["version"]
    icon_path = root / "icons" / f"{app}.png"
    icon = icon_path.read_bytes() if icon_path.is_file() else None
    if apk_bytes is not None and len(apk_bytes) <= MAX_DOCUMENT_BYTES:
        caption = build_caption(app, source, version, download_url, False, root=root)
        files = {"document": (entry["apk"], apk_bytes,
                              "application/vnd.android.package-archive")}
        if icon:
            files["thumbnail"] = ("icon.png", icon, "image/png")
        result = _call(token, "sendDocument", files=files,
                       data={"chat_id": chat_id, "caption": caption})
    elif icon:
        caption = build_caption(app, source, version, download_url, True, root=root)
        result = _call(token, "sendPhoto",
                       files={"photo": ("icon.png", icon, "image/png")},
                       data={"chat_id": chat_id, "caption": caption})
    else:
        caption = build_caption(app, source, version, download_url, True, root=root)
        result = _call(token, "sendMessage",
                       data={"chat_id": chat_id, "text": caption})
    if result.get("ok"):
        return (result.get("result") or {}).get("message_id")
    print(f"  telegram post failed for {app}: "
          f"{result.get('description', 'unknown error')}")
    return None
