"""How ``opus_manage prune`` reads a search's last use from either brand's driver.

The pruner compares a search's ``last_used_at`` as it read it with the value it reads
again under the row's lock, and with the time before which a search is stale. MySQL's
driver returns the column with no time zone, and PostgreSQL's returns a ``timestamptz``
with the connection's; both have to come out as the same aware UTC time.
"""

import datetime
import zoneinfo

import pytest

from opus_app.apps.search.management.commands.prune import _aware

_UTC_TIME = datetime.datetime(2026, 12, 17, 5, 45, 2, tzinfo=datetime.UTC)


def test_a_naive_time_is_read_as_utc() -> None:
    """MySQL's driver gives the stored UTC time with no zone."""
    assert _aware(_UTC_TIME.replace(tzinfo=None)) == _UTC_TIME
    assert _aware(_UTC_TIME.replace(tzinfo=None)).tzinfo is datetime.UTC


@pytest.mark.parametrize('zone', ['UTC', 'America/Los_Angeles'])
def test_an_aware_time_keeps_its_instant(zone: str) -> None:
    """PostgreSQL's driver gives the instant in the connection's zone, whichever it is."""
    local = _UTC_TIME.astimezone(zoneinfo.ZoneInfo(zone))
    assert _aware(local) == _UTC_TIME
    assert _aware(local).tzinfo is datetime.UTC
