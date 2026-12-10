"""Telegram, for the ventilation advice.

Sends straight to the Bot API with a bot and chat you already own; there is no
second channel to set up. A failed send never touches the control loop.

Credentials are looked up, never stored here: the environment first
(BREATHE_TELEGRAM_BOT_TOKEN and BREATHE_TELEGRAM_CHAT_ID), then
~/.config/breathe/telegram.json as {"bot_token": ..., "chat_id": ...}.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import requests

SEARCH = [
    Path.home() / ".config" / "breathe" / "telegram.json",
]


def credentials() -> tuple[str, str] | None:
    token = os.environ.get("BREATHE_TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("BREATHE_TELEGRAM_CHAT_ID")
    if token and chat:
        return token, chat
    for path in SEARCH:
        try:
            blob = json.loads(path.read_text())
            if blob.get("bot_token") and blob.get("chat_id"):
                return str(blob["bot_token"]), str(blob["chat_id"])
        except Exception:
            continue
    return None


def send(html: str) -> bool:
    """Best effort. A failed notification must never disturb the control loop."""
    creds = credentials()
    if not creds:
        return False
    token, chat = creds
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": html, "parse_mode": "HTML",
                  "link_preview_options": {"is_disabled": True}},
            timeout=10)
        return resp.ok
    except Exception:
        return False
