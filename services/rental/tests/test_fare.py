from datetime import datetime, timedelta

import pytest

from rental.domain import ApiError, fare


def test_practice_trip_costs_49635_kopecks() -> None:
    start = datetime.fromisoformat("2026-10-20T08:52:00+00:00")
    wait = datetime.fromisoformat("2026-10-20T09:15:00+00:00")
    resume = datetime.fromisoformat("2026-10-20T09:22:10+00:00")
    finish = datetime.fromisoformat("2026-10-20T09:38:10+00:00")
    assert (
        fare(
            [
                ("driving", start, wait),
                ("waiting", wait, resume),
                ("driving", resume, finish),
            ],
            1190,
            450,
        )
        == 49635
    )


def test_each_period_is_rounded_before_adding_its_price() -> None:
    start = datetime.fromisoformat("2026-10-20T09:00:00+00:00")
    wait = start + timedelta(seconds=20)
    resume = wait + timedelta(seconds=10)
    finish = resume + timedelta(seconds=20)
    split = [
        ("driving", start, wait),
        ("waiting", wait, resume),
        ("driving", resume, finish),
    ]
    stop = start + timedelta(seconds=40)
    combined = [("driving", start, stop), ("waiting", stop, finish)]
    assert fare(split, 1190, 450) == 397 + 75 + 397
    assert fare(combined, 1190, 450) == 793 + 75


@pytest.mark.parametrize(
    ("microseconds", "expected"),
    [(0, 0), (499_999, 0), (500_000, 1), (500_001, 1), (60_000_000, 60)],
)
def test_rounds_half_a_kopeck_up(microseconds: int, expected: int) -> None:
    start = datetime.fromisoformat("2026-10-20T09:00:00+00:00")
    end = start + timedelta(microseconds=microseconds)
    assert fare([("driving", start, end)], 60, 0) == expected


def test_sub_half_kopeck_periods_round_to_zero_individually() -> None:
    start = datetime.fromisoformat("2026-10-20T09:00:00+00:00")
    wait = start + timedelta(milliseconds=400)
    end = wait + timedelta(milliseconds=200)
    assert fare([("driving", start, wait), ("waiting", wait, end)], 60, 120) == 0


def test_negative_duration_is_invalid() -> None:
    start = datetime.fromisoformat("2026-10-20T09:00:00+00:00")
    with pytest.raises(ValueError, match="Negative segment duration"):
        fare([("driving", start, start - timedelta.resolution)], 1190, 450)


def test_total_must_fit_in_a_signed_bigint() -> None:
    start = datetime.fromisoformat("2026-10-20T09:00:00+00:00")
    wait = start + timedelta(minutes=1)
    end = wait + timedelta(minutes=1)
    segments = [("driving", start, wait), ("waiting", wait, end)]
    assert fare(segments, 2**63 - 2, 1) == 2**63 - 1
    with pytest.raises(ApiError, match="fare_overflow"):
        fare(segments, 2**63 - 1, 1)
