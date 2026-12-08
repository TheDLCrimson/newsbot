"""Date handling.

Everything is stored in UTC and shown to readers in Vietnam time (GMT+7).
Feeds publish dates in many shapes, so parsing is defensive:
a date without an offset is read in the source's own timezone, never silently as UTC.
"""

import re
from datetime import UTC, datetime, tzinfo
from zoneinfo import ZoneInfo

from dateutil import parser as dateparser

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")

# dateutil reads "GMT+7" POSIX-style, meaning UTC-7 (GameK publishes dates like this).
# Rewrite it to a plain "+0700" offset before parsing.
_GMT_OFFSET = re.compile(r"\b(?:GMT|UTC)\s*([+-])(\d{1,2})(?::?(\d{2}))?\b")


def parse_date(raw: str | None, default_tz: tzinfo) -> datetime | None:
    """Parse a feed date into an aware UTC datetime, or None if it is unusable."""
    if not raw or not raw.strip():
        return None
    text = _GMT_OFFSET.sub(lambda m: f"{m[1]}{int(m[2]):02d}{m[3] or '00'}", raw.strip())
    try:
        parsed = dateparser.parse(text)
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=default_tz)
    return parsed.astimezone(UTC)


def utcnow() -> datetime:
    return datetime.now(UTC)


def vn_day(value: datetime) -> str:
    """The Vietnam-time calendar day, YYYY-MM-DD. A day boundary is 17:00 UTC."""
    return value.astimezone(VN_TZ).date().isoformat()


def to_db(value: datetime) -> str:
    """Serialize for SQLite. A fixed UTC format keeps string comparison chronological."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_db(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
