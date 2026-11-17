"""Deep-link generation and parsing for the user-facing bot."""

import re
from typing import Optional
from urllib.parse import parse_qs, urlparse

from src.config import settings

_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{5,32}$")
_MEDIA_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def generate_deep_link(media_id: str, bot_username: Optional[str] = None) -> str:
    username = (bot_username or settings.primary_bot_username or "").lstrip("@")
    if not _USERNAME_PATTERN.fullmatch(username):
        raise ValueError("A valid Primary Bot username is required.")
    if not _MEDIA_ID_PATTERN.fullmatch(media_id):
        raise ValueError("Invalid media ID.")
    return f"https://t.me/{username}?start={media_id}"


def extract_media_id_from_deep_link(deep_link: str) -> Optional[str]:
    try:
        parsed = urlparse(deep_link)
        if parsed.scheme not in ("http", "https") or parsed.netloc.lower() not in (
            "t.me",
            "www.t.me",
        ):
            return None
        media_id = parse_qs(parsed.query).get("start", [None])[0]
        return media_id if media_id and _MEDIA_ID_PATTERN.fullmatch(media_id) else None
    except (TypeError, ValueError):
        return None
