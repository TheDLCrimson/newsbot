from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from newsbot.timeutil import VN_TZ, from_db, parse_date, to_db

UTC_TZ = ZoneInfo("UTC")


# Every raw format below was seen in a real feed from sources.yaml.
@pytest.mark.parametrize(
    ("raw", "expected_utc"),
    [
        # VnExpress: RFC 822 with numeric offset
        ("Tue, 22 Sep 2026 14:54:15 +0700", datetime(2026, 9, 22, 7, 54, 15, tzinfo=UTC)),
        # Thanh Nien: two-digit year
        ("Tue, 22 Sep 26 22:53:35 +0700", datetime(2026, 9, 22, 15, 53, 35, tzinfo=UTC)),
        # Genk: two-digit offset
        ("Tue, 22 Sep 2026 22:50:51 +07", datetime(2026, 9, 22, 15, 50, 51, tzinfo=UTC)),
        # GameK: "GMT+7" must mean UTC+7, not dateutil's POSIX reading of UTC-7
        ("Tue, 22 Sep 2026 21:05:00 GMT+7", datetime(2026, 9, 22, 14, 5, tzinfo=UTC)),
        # BBC: named GMT
        ("Tue, 22 Sep 2026 14:03:20 GMT", datetime(2026, 9, 22, 14, 3, 20, tzinfo=UTC)),
        # The Verge: ISO 8601
        ("2026-09-22T15:47:45+00:00", datetime(2026, 9, 22, 15, 47, 45, tzinfo=UTC)),
        # Yahoo Finance: negative offset
        ("Tue, 22 Sep 2026 11:51:19 -0400", datetime(2026, 9, 22, 15, 51, 19, tzinfo=UTC)),
    ],
)
def test_parses_real_feed_formats(raw: str, expected_utc: datetime) -> None:
    assert parse_date(raw, UTC_TZ) == expected_utc


def test_naive_date_uses_source_timezone() -> None:
    # Tuoi Tre publishes local time with no offset.
    parsed = parse_date("9/22/2026 9:18:00 PM", VN_TZ)
    assert parsed == datetime(2026, 9, 22, 14, 18, tzinfo=UTC)


def test_gmt_offset_with_minutes() -> None:
    parsed = parse_date("Tue, 22 Sep 2026 21:05:00 GMT+05:30", UTC_TZ)
    assert parsed == datetime(2026, 9, 22, 15, 35, tzinfo=UTC)


@pytest.mark.parametrize("raw", [None, "", "   ", "not a date", "32/13/2026"])
def test_unusable_dates_return_none(raw: str | None) -> None:
    assert parse_date(raw, VN_TZ) is None


def test_db_round_trip_is_utc_and_sortable() -> None:
    local = datetime(2026, 9, 22, 7, 0, tzinfo=VN_TZ)
    assert to_db(local) == "2026-09-22T00:00:00Z"
    assert from_db(to_db(local)) == local
    assert to_db(datetime(2026, 9, 9, tzinfo=UTC)) < to_db(datetime(2026, 9, 10, tzinfo=UTC))
