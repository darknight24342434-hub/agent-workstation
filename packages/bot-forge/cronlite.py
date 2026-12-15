"""Small cron subset, without third-party packages.
Supports five numeric fields, *, */n, a-b, a,b, a-b/n; Sunday 0/7;
@hourly/@daily/@weekly/@monthly, @every <n>s|m|h|d, CRON_TZ=<IANA>.
Rejects L, W, #, ?, six fields, names and all other syntax with
CRON_UNSUPPORTED:<reason>. DOM/DOW use traditional cron OR semantics.
@every is aligned to the Unix epoch (UTC); naive datetimes use a naive
1970-01-01 anchor. next_after is strictly after dt, at second precision.
Cron matches a whole minute; next_after returns its second-zero boundary.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
import zoneinfo

UTC = timezone.utc
ALIASES = {"@hourly": "0 * * * *", "@daily": "0 0 * * *",
           "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *"}


def unsupported(reason):
    raise ValueError("CRON_UNSUPPORTED:" + reason)


@lru_cache(maxsize=64)
def get_zone(name):
    try:
        return zoneinfo.ZoneInfo(name)
    except zoneinfo.ZoneInfoNotFoundError:
        # Windows often ships no TZif files. Use the existing registered Git
        # data directory, never a fixed executable path or approximate offset.
        import toolpath
        try:
            data = toolpath.resolve("git").parent.parent / "mingw64" / "share" / "zoneinfo"
            if data.is_dir():
                zoneinfo.reset_tzpath((*zoneinfo.TZPATH, str(data)))
                return zoneinfo.ZoneInfo(name)
        except (toolpath.ToolNotFound, zoneinfo.ZoneInfoNotFoundError):
            pass
        unsupported("unknown timezone or missing IANA data: " + name)
    except ValueError:
        unsupported("invalid timezone: " + str(name))


def _field(text, low, high):
    values = set()
    for part in text.split(","):
        m = re.fullmatch(r"(\*|[0-9]+(?:-[0-9]+)?)(?:/([1-9][0-9]*))?", part)
        if not m:
            unsupported("invalid field: " + text)
        base, step = m[1], int(m[2] or 1)
        if m[2] and base != "*" and "-" not in base:
            unsupported("step requires * or range: " + text)
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start, end = map(int, base.split("-"))
        else:
            start = end = int(base)
        if not low <= start <= end <= high or step > high - low + 1:
            unsupported("field out of range: " + text)
        values.update(range(start, end + 1, step))
    return frozenset(values)


@lru_cache(maxsize=512)
def parse(expr):
    if not isinstance(expr, str) or not expr.strip():
        unsupported("empty expression")
    text = expr.strip()
    zone = None
    if text.startswith("CRON_TZ="):
        parts = text.split(None, 1)
        if len(parts) != 2:
            unsupported("missing expression after CRON_TZ")
        zone = get_zone(parts[0][8:])
        text = parts[1].strip()
    if text.startswith("@every"):
        m = re.fullmatch(r"@every ([1-9][0-9]*)([smhd])", text)
        if not m:
            unsupported("expected @every <positive integer>s|m|h|d")
        seconds = int(m[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m[2]]
        if seconds > 315537897599:
            unsupported("interval exceeds datetime range")
        return zone, seconds, None, None
    text = ALIASES.get(text, text)
    fields = text.split()
    if len(fields) != 5:
        unsupported("expected five numeric fields")
    values = [_field(f, lo, hi) for f, (lo, hi) in
              zip(fields, [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)])]
    values[4] = frozenset(x % 7 for x in values[4])
    return zone, None, values, (fields[2].startswith("*"), fields[4].startswith("*"))


def localize(dt, zone):
    if zone is None:
        return dt
    return dt.replace(tzinfo=zone) if dt.tzinfo is None else dt.astimezone(zone)


def _day(dt, fields, wild):
    dom, dow = dt.day in fields[2], (dt.weekday() + 1) % 7 in fields[4]
    return (dom and dow) if any(wild) else (dom or dow)


def matches(expr, dt):
    zone, seconds, fields, wild = parse(expr)
    value = localize(dt, zone)
    if seconds is not None:
        point = value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value
        delta = point - datetime(1970, 1, 1)
        return delta.microseconds == 0 and (delta.days * 86400 + delta.seconds) % seconds == 0
    return (value.minute in fields[0] and value.hour in fields[1]
            and value.month in fields[3] and _day(value, fields, wild))


def next_after(expr, dt):
    zone, seconds, fields, wild = parse(expr)
    value = localize(dt, zone)
    if seconds is not None:
        anchor = datetime(1970, 1, 1, tzinfo=UTC) if value.tzinfo else datetime(1970, 1, 1)
        point = value.astimezone(UTC) if value.tzinfo else value
        elapsed = (point - anchor).total_seconds()
        try:
            result = anchor + timedelta(seconds=(math.floor(elapsed / seconds) + 1) * seconds)
        except OverflowError:
            unsupported("no next occurrence within datetime range")
        return result.astimezone(value.tzinfo) if value.tzinfo else result
    # Enumerate calendar days, not millions of minutes. One Gregorian cycle
    # proves impossibility (e.g. February 30); UTC comparison handles DST folds.
    day = value.date()
    cutoff = value.astimezone(UTC) if value.tzinfo else value
    for _ in range(146097 + 1):
        if day.month in fields[3] and _day(day, fields, wild):
            candidates = []
            for hour in sorted(fields[1]):
                for minute in sorted(fields[0]):
                    for fold in ((0, 1) if value.tzinfo else (0,)):
                        candidate = datetime(day.year, day.month, day.day, hour, minute,
                                             tzinfo=value.tzinfo, fold=fold)
                        absolute = candidate.astimezone(UTC) if value.tzinfo else candidate
                        if value.tzinfo and absolute.astimezone(value.tzinfo).replace(tzinfo=None) != candidate.replace(tzinfo=None):
                            continue  # nonexistent spring-forward wall time
                        if absolute > cutoff:
                            candidates.append((absolute, candidate))
            if candidates:
                return min(candidates, key=lambda pair: pair[0])[1]
        try:
            day += timedelta(days=1)
        except OverflowError:
            break
    unsupported("no next occurrence within a Gregorian cycle")
