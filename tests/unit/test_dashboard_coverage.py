from datetime import UTC, date, datetime

import pandas as pd
import pytest

from bus_checker.dashboard.stats import collection_coverage, delay_estimate_text, histogram_quantiles


@pytest.mark.parametrize(
    ("day", "as_of", "expected"),
    [
        (date(2026, 4, 5), datetime(2026, 4, 6, tzinfo=UTC), 300),
        (date(2026, 9, 27), datetime(2026, 9, 28, tzinfo=UTC), 276),
        (date(2026, 11, 28), datetime(2026, 11, 28, 23, tzinfo=UTC), 288),
        (date(2026, 11, 28), datetime(2026, 11, 27, 23, 2, tzinfo=UTC), 144),
    ],
)
def test_collection_counts_completed_auckland_slots(day, as_of, expected):
    volume = pd.DataFrame(
        [
            {
                "feed": "trip_updates",
                "first_api_date": day,
                "collection_date": day,
                "coverage_as_of": as_of,
                "successful_api_slots": 2,
            }
        ]
    )
    assert collection_coverage(volume, day, day) == (2, expected, 1, as_of)
    assert collection_coverage(volume, date(2000, 1, 1), date(2000, 1, 1)) == (0, 0, 0, as_of)


@pytest.mark.parametrize(("bucket", "label"), [(-15, "<-14 min"), (30, "≥30 min")])
def test_clamped_delay_quantiles_show_only_the_bound(bucket, label):
    q = histogram_quantiles(pd.Series([bucket]), pd.Series([100]))
    assert delay_estimate_text(q[0.9]) == label
    assert delay_estimate_text(0.0) == "0.0 min"
