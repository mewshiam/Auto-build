#!/usr/bin/env python3
"""Delete specific messages from the Telegram channel (one-off cleanup).

Used when old posts must go (e.g. superseded by a re-post with a new
caption). The bot must be a channel admin with delete permission;
otherwise the API refuses with MESSAGE_DELETE_FORBIDDEN.

Usage: python scripts/delete_channel_posts.py "10,11,12,13"  (or space-separated)

Env:
  TELEGRAM_BOT_TOKEN   Bot token (GitHub secret). Never printed.
  TELEGRAM_CHAT_ID     Channel id (e.g. -100...) or @username.

Exit codes: 0 when every listed message was deleted, 1 if any failed.
"""
import os
import sys

import requests

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"


def main() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        print("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
        return 1
    raw = " ".join(sys.argv[1:]).replace(",", " ")
    ids = [int(x) for x in raw.split() if x.strip().isdigit()]
    if not ids:
        print("No message ids given")
        return 1
    failed = 0
    for mid in ids:
        try:
            resp = requests.post(
                TELEGRAM_API.format(token=token, method="deleteMessage"),
                data={"chat_id": chat_id, "message_id": mid},
                timeout=60,
            )
            data = resp.json()
        except Exception as e:  # noqa: BLE001 - report and continue
            print(f"  {mid}: request failed: {e}")
            failed += 1
            continue
        if data.get("ok"):
            print(f"  {mid}: deleted")
        else:
            print(f"  {mid}: FAILED: {data.get('description', data)}")
            failed += 1
    print(f"Done: {len(ids) - failed} deleted, {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
