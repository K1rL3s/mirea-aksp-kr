from datetime import datetime, timedelta

from rental.domain import fare


def test_practice_trip_costs_50010_kopecks():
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
        == 50010
    )


def test_rounds_each_segment_up_and_zero_costs_nothing():
    start = datetime.fromisoformat("2026-10-20T09:00:00+00:00")
    second = start + timedelta(microseconds=1)
    finish = second + timedelta(minutes=1, microseconds=1)
    assert (
        fare(
            [
                ("driving", start, start),
                ("driving", start, second),
                ("driving", second, finish),
            ],
            1190,
            450,
        )
        == 3570
    )
