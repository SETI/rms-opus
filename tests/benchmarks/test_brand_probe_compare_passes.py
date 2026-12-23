"""What a probe comparison counts in a pass some units did not run in, and what it says of the dump."""

from pathlib import Path
from typing import Any

from benchmarks.brand_probe import compare_sessions, render
from benchmarks.brand_probe._compare import NOT_RUN, verdict_counts
from benchmarks.brand_probe._session import BASELINE, COLD, WARM
from benchmarks.brand_probe._timings import comparable_units
from tests.benchmarks.test_brand_probe_compare import (
    DIFFERENT,
    OTHER,
    _details,
    _section,
    _sessions,
)


def _cold_without_other(tmp_path: Path, **options: Any) -> list[dict[str, Any]]:
    """Return a session of each brand whose cold pass ran block ``search.a/one`` alone."""
    details = [
        _details('mysql', tmp_path / 'm', cold=1, **options),
        _details('postgresql', tmp_path / 'p', cold=1, **options),
    ]
    for entry in details:
        del entry['passes'][COLD][BASELINE]['blocks']['meta.b/two']
    return details


def test_a_unit_neither_brand_ran_in_a_pass_has_no_verdict_there(tmp_path: Path) -> None:
    """Its warm verdict stands; in the cold pass it is not run, and not comparable."""
    comparison = compare_sessions(_sessions(_cold_without_other(tmp_path)))
    verdict = comparison.verdicts[BASELINE][(OTHER, 'statement')]
    assert (verdict.verdict_in(WARM), verdict.verdict_in(COLD)) == ('equal', NOT_RUN)
    assert (verdict.comparable_in(WARM), verdict.comparable_in(COLD)) == (True, False)


def test_a_pass_counts_and_times_only_the_units_run_in_it(tmp_path: Path) -> None:
    """The cold pass counts the two statements it ran; the warm pass all three."""
    comparison = compare_sessions(_sessions(_cold_without_other(tmp_path)))
    counts = {count.pass_name: dict(count.verdicts) for count in verdict_counts(comparison)}
    assert counts == {WARM: {'equal': 3}, COLD: {'equal': 2}}
    assert comparable_units(comparison, COLD, [BASELINE])['meta.b/two'] == frozenset()
    assert comparable_units(comparison, WARM, [BASELINE])['meta.b/two'] == frozenset(
        {(OTHER, 'statement')}
    )


def test_a_unit_not_run_in_a_pass_is_not_listed_as_unequal_there(tmp_path: Path) -> None:
    """Its rows differ where it ran, and only there is it listed."""
    details = _cold_without_other(tmp_path)
    details[1] = _details(
        'postgresql', tmp_path / 'p', cold=1, changes={(OTHER, 'statement'): DIFFERENT}
    )
    del details[1]['passes'][COLD][BASELINE]['blocks']['meta.b/two']
    text = _section(
        render(compare_sessions(_sessions(details)), tmp_path / 'differences'),
        'Statements not equal',
    )
    listed = [line for line in text.splitlines() if f'`{OTHER}`' in line]
    assert [line.split('|')[1].strip() for line in listed] == [WARM]


def test_sessions_that_record_no_verified_load_are_said_to(tmp_path: Path) -> None:
    """Nothing in them shows that the two brands timed copies of one dump."""
    details = [_details('mysql', tmp_path / 'm'), _details('postgresql', tmp_path / 'p')]
    text = render(compare_sessions(_sessions(details)), tmp_path / 'differences')
    assert 'No session records the verified loads it timed (`verified_loads`)' in text


def test_sessions_that_record_their_verified_loads_say_nothing_of_it(tmp_path: Path) -> None:
    """The comparison refused any other dump before it rendered."""
    details = [_details('mysql', tmp_path / 'm'), _details('postgresql', tmp_path / 'p')]
    for entry in details:
        entry['verified_loads'] = {'reload': {'dump': 'd'}, 'postgresql': {'dump': 'd'}}
    text = render(compare_sessions(_sessions(details)), tmp_path / 'differences')
    assert 'verified_loads' not in text
