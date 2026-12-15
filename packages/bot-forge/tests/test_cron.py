from datetime import datetime, timezone
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cronlite


@pytest.mark.parametrize("expr,when,expected", [
    ("* * * * *", "2026-10-15 08:32", True),
    ("*/15 9-17 * * 1-5", "2026-10-15 09:15", True),
    ("*/15 9-17 * * 1-5", "2026-10-15 09:16", False),
    ("*/15 9-17 * * 1-5", "2026-10-17 09:15", False),
    ("*/15 9-17 * * 1-5", "2026-10-15 18:15", False),
    ("1,15,45 9 * * *", "2026-10-15 09:45", True),
    ("10-30/5 * * * *", "2026-10-15 09:25", True),
    ("10-30/5 * * * *", "2026-10-15 09:26", False),
    ("0 0 * * 0", "2026-10-18 00:00", True),
    ("0 0 * * 7", "2026-10-18 00:00", True),
    ("0 0 * * 5-7", "2026-10-18 00:00", True),
    ("0 0 31 * *", "2026-10-31 00:00", True),
    ("0 0 31 * *", "2026-11-30 00:00", False),
    ("@hourly", "2026-10-15 09:00", True),
    ("@daily", "2026-10-15 00:00", True),
    ("@weekly", "2026-10-18 00:00", True),
    ("@monthly", "2026-11-01 00:00", True),
    ("@monthly", "2026-11-02 00:00", False),
    ("@every 30m", "1970-01-01 00:30", True),
    ("@every 2h", "1970-01-01 01:00", False),
    ("@every 1d", "1970-01-02 00:00", True),
    ("0 0 1 * 1", "2026-10-19 00:00", True),
    ("0 0 1 * 1", "2026-11-01 00:00", True),
])
def test_matches(expr, when, expected):
    assert cronlite.matches(expr, datetime.fromisoformat(when)) is expected


@pytest.mark.parametrize("expr", [
    "0 0 L * *", "0 0 15W * *", "0 0 * * 1#2", "? * * * *",
    "0 0 0 * * *", "0 0 * JAN *", "0 0 * * MON", "@yearly",
    "60 * * * *", "0 24 * * *", "0 0 0 * *", "0 0 * 13 *",
    "0 0 * * 8", "*/0 * * * *", "5-1 * * * *", "1/2 * * * *",
    "*,,2 * * * *", "@every 0s", "@every 1w", "@every -2m", "",
    "CRON_TZ=No/SuchZone * * * * *", "CRON_TZ=Asia/Taipei",
])
def test_rejected(expr):
    with pytest.raises(ValueError, match="CRON_UNSUPPORTED:"):
        cronlite.matches(expr, datetime(2026, 10, 15))


@pytest.mark.parametrize("expr,start,expected", [
    ("0 0 31 * *", "2026-04-30 00:00", "2026-05-31 00:00"),
    ("0 0 29 2 *", "2096-02-29 00:00", "2104-02-29 00:00"),
    ("@monthly", "2026-12-31 12:00", "2027-01-01 00:00"),
    ("@hourly", "2026-10-15 09:00", "2026-10-15 10:00"),
    ("@weekly", "2026-10-18 00:00", "2026-10-25 00:00"),
    ("@every 30m", "1970-01-01 00:30", "1970-01-01 01:00"),
    ("@every 7s", "1970-01-01 00:00:06", "1970-01-01 00:00:07"),
    ("@every 1d", "1970-01-01 01:00", "1970-01-02 00:00"),
])
def test_next(expr, start, expected):
    actual = cronlite.next_after(expr, datetime.fromisoformat(start))
    assert actual == datetime.fromisoformat(expected)
    assert cronlite.matches(expr, actual)


def test_timezone_prefix_and_interval():
    dt = datetime(2026, 10, 15, 0, 32, tzinfo=timezone.utc)
    assert cronlite.matches("CRON_TZ=Asia/Taipei 32 8 * * *", dt)
    assert not cronlite.matches("CRON_TZ=UTC 32 8 * * *", dt)
    result = cronlite.next_after("CRON_TZ=Asia/Taipei @daily", dt)
    assert result.isoformat() == "2026-10-16T00:00:00+08:00"
    assert cronlite.matches("@every 30m", datetime(2026, 10, 15, 8, 30, tzinfo=cronlite.get_zone("Asia/Taipei")))


def test_subminute_precision_and_impossible():
    assert cronlite.matches("@every 7s", datetime(1970, 1, 1, 0, 0, 7))
    assert not cronlite.matches("@every 7s", datetime(1970, 1, 1, 0, 0, 7, 1))
    with pytest.raises(ValueError, match="no next occurrence"):
        cronlite.next_after("0 0 30 2 *", datetime(2026, 1, 1))


def test_dst_gap_and_fold():
    zone = cronlite.get_zone("America/New_York")
    start = datetime(2026, 3, 8, 1, 59, tzinfo=zone)
    assert cronlite.next_after("30 2 * * *", start).day == 9
    first = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=0)
    second = cronlite.next_after("30 1 * * *", first)
    assert second.fold == 1 and second.timestamp() > first.timestamp()
