"""Small helpers shared by the rest of rewind. Standard library only."""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

_UTC = timezone.utc

_REL_UNITS = {
    "s": "seconds", "sec": "seconds", "secs": "seconds",
    "second": "seconds", "seconds": "seconds",
    "m": "minutes", "min": "minutes", "mins": "minutes",
    "minute": "minutes", "minutes": "minutes",
    "h": "hours", "hr": "hours", "hrs": "hours",
    "hour": "hours", "hours": "hours",
    "d": "days", "day": "days", "days": "days",
    "w": "weeks", "week": "weeks", "weeks": "weeks",
    "mo": "months", "month": "months", "months": "months",
    "y": "years", "year": "years", "years": "years",
}

_UNIT_DAYS = {"months": 30, "years": 365}

_REL_RE = re.compile(r"^(\d+)\s*([a-zA-Z]+)$")

_ABS_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d",
    "%d-%m-%Y",
    "%H:%M:%S",
    "%H:%M",
)


def now_utc() -> datetime:
    """Current time as a timezone-aware UTC datetime."""
    return datetime.now(_UTC)


def norm_rel(path) -> str:
    """Normalise a relative path to forward slashes without a leading './'."""
    p = str(path)
    if os.sep == "\\":  # Elsewhere a backslash is part of the name.
        p = p.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.strip("/")


def parse_when(text: str, base: datetime = None) -> datetime:
    """Parse a human time expression into an aware UTC datetime.

    Accepts relative offsets ("2h", "30 minutes", "3 days"), the words
    "now", "today" and "yesterday", and a range of absolute date/time
    formats. Naive absolute times are treated as local time. A month counts as
    30 days and a year as 365. Raises ValueError for anything else.
    """
    base = base or now_utc()
    raw = (text or "").strip()
    low = raw.lower()

    if low in ("", "now"):
        return base
    # Wall-clock time here, without an offset: the offset can differ from one day
    # to the next, so it is added last.
    local = base.astimezone().replace(tzinfo=None)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if low == "today":
        return midnight.astimezone(_UTC)
    if low == "yesterday":
        return (midnight - timedelta(days=1)).astimezone(_UTC)

    m = _REL_RE.match(low)
    if m:
        amount = int(m.group(1))
        unit = _REL_UNITS.get(m.group(2))
        if unit is None:
            raise ValueError("unknown time unit: " + m.group(2))
        if unit in _UNIT_DAYS:
            amount, unit = amount * _UNIT_DAYS[unit], "days"
        try:
            return base - timedelta(**{unit: amount})
        except OverflowError:
            raise ValueError("too long ago: " + raw)

    for fmt in _ABS_FORMATS:
        try:
            dt = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if fmt in ("%H:%M:%S", "%H:%M"):
            dt = datetime.combine(local.date(), dt.time())
        return dt.astimezone(_UTC)

    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        raise ValueError("cannot understand time: " + raw)
    return dt.astimezone(_UTC)


def human_duration(seconds: float) -> str:
    """Render a duration in seconds as a short English phrase."""
    seconds = max(0.0, float(seconds))
    if seconds < 2:
        return "just now"
    units = (
        ("year", 31536000), ("month", 2592000), ("week", 604800),
        ("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1),
    )
    for name, span in units:
        if seconds >= span:
            n = int(seconds // span)
            return "{} {}{}".format(n, name, "" if n == 1 else "s")
    return "just now"


def human_age(iso_time: str, base: datetime = None) -> str:
    """Render how long ago an ISO-8601 timestamp was."""
    base = base or now_utc()
    try:
        t = datetime.fromisoformat(iso_time)
    except ValueError:
        return iso_time
    if t.tzinfo is None:
        t = t.replace(tzinfo=_UTC)
    secs = (base - t).total_seconds()
    if secs < 2:
        return "just now"
    return human_duration(secs) + " ago"


def human_size(n: float) -> str:
    """Render a byte count with a sensible unit."""
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024 or unit == "PB":
            if unit == "B":
                return "{} B".format(int(n))
            return "{:.1f} {}".format(n, unit)
        n /= 1024.0
    return "{:.1f} PB".format(n)


def find_vault(start) -> Path:
    """Walk upwards from ``start`` looking for a rewind vault directory."""
    p = Path(start)
    try:
        p = p.resolve()
    except OSError:
        p = p.absolute()
    if p.is_file():
        p = p.parent
    while True:
        candidate = p / ".rewind"
        if (candidate / "config.json").is_file():
            return candidate.parent
        if p.parent == p:
            return None
        p = p.parent
