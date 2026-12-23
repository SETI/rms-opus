"""What a probe comparison refuses to set side by side, and what it says of one-sided figures."""

import json
from pathlib import Path
from typing import Any

import pytest

from benchmarks.bench_server import GIB
from benchmarks.brand_probe import compare_sessions, render, rows_verdict
from benchmarks.brand_probe._compare import check_sessions, load_sessions
from benchmarks.brand_probe._session import BASELINE, COLD, RUN_KIND, WARM
from benchmarks.results import ResultError
from tests.benchmarks.test_brand_probe_compare import (
    BUILD,
    VARIANT,
    _details,
    _entry,
    _observation,
    _pair,
    _read,
    _rendered,
    _section,
    _sessions,
)


def _loads(dump: Any) -> dict[str, Any]:
    """Return the completion records a verification of one dump's two loads holds."""
    return {
        'reload': {'dump': dump, 'finished': 'r'},
        'postgresql': {'dump': dump, 'finished': 'p'},
    }


def test_sessions_of_one_verified_dump_are_compared() -> None:
    """The same dump, however its fingerprint's keys were ordered, is one copy."""
    details = _pair()
    details[0]['verified_loads'] = _loads({'path': 'd', 'size': 1})
    details[1]['verified_loads'] = _loads({'size': 1, 'path': 'd'})
    check_sessions(_sessions(details))


def test_sessions_of_two_verified_dumps_are_refused() -> None:
    """A copy loaded again from another dump is not the rows the other session timed."""
    details = _pair()
    details[0]['verified_loads'] = _loads('a')
    details[1]['verified_loads'] = _loads('b')
    with pytest.raises(ResultError, match=r'differ in the verified dump timed'):
        check_sessions(_sessions(details))


def test_a_session_that_records_no_verified_dump_is_refused_beside_one_that_does() -> None:
    """Which dump the older session timed is unknown, and the refusal says so."""
    details = _pair()
    details[1]['verified_loads'] = _loads('a')
    with pytest.raises(ResultError) as refused:
        check_sessions(_sessions(details))
    assert str(refused.value).startswith(
        'mysql_0.json[0] record no verified_loads, so which verified dump they timed is unknown'
    )


def test_a_variant_of_one_name_with_two_settings_is_refused() -> None:
    """Two settings are two variants; their timings are not pooled under one name."""
    details = [*_pair(), _details('postgresql', Path('p'))]
    details[1]['variants'] = {VARIANT: {'random_page_cost': '1.1'}}
    details[2]['variants'] = {VARIANT: {'random_page_cost': '2.0'}}
    with pytest.raises(ResultError, match=f'differ in the settings of variant {VARIANT}'):
        check_sessions(_sessions(details))


def test_a_variant_of_one_name_and_one_setting_is_pooled() -> None:
    """The same settings recorded by two sessions are one variant."""
    details = [*_pair(), _details('postgresql', Path('p'))]
    for entry in details[1:]:
        entry['variants'] = {VARIANT: {'random_page_cost': '1.1'}}
    check_sessions(_sessions(details))


def test_a_pass_one_brand_alone_ran_is_missing_there() -> None:
    """Rows equal in the warm pass say nothing of a cold pass only PostgreSQL made."""
    verdict = rows_verdict(
        [_observation('mysql', _read('a', 'm'))],
        [
            _observation('postgresql', _read('a', 'm')),
            _observation('postgresql', _read('a', 'm'), COLD),
        ],
        _entry('search.a/one', 0, 'read'),
    )
    assert (verdict.verdict_in(WARM), verdict.verdict_in(COLD)) == ('equal', 'missing')
    assert (verdict.comparable_in(WARM), verdict.comparable_in(COLD)) == (True, False)


def test_a_variant_run_in_the_cold_pass_has_columns_there(tmp_path: Path) -> None:
    """The variant's columns follow the passes it ran in, not the warm pass alone."""
    details = [
        _details('mysql', tmp_path / 'm', cold=1),
        _details('postgresql', tmp_path / 'p', variant={}, cold=1),
    ]
    passes = details[1]['passes']
    passes[COLD][VARIANT] = passes[COLD][BASELINE]
    text = render(compare_sessions(_sessions(details)), tmp_path / 'differences')
    header = _section(text, 'Blocks, cold pass').splitlines()[2]
    assert f'PostgreSQL variant {VARIANT} (ms)' in header


def test_recovery_is_reported_without_a_connection_cost(tmp_path: Path) -> None:
    """Reconnections come from the passes, whichever server's cost was not measured."""
    details = _pair()
    del details[0]['connection_cost']
    details[1]['passes'][WARM][BASELINE]['connections'] = {
        'opened': 2,
        'reconnected': [{'block': 'search.a/one', 'key': BUILD, 'part': 'select', 'error': 'x'}],
        'transactions_rolled_back': [],
    }
    text = _section(
        render(compare_sessions(_sessions(details)), tmp_path / 'differences'), 'Connection cost'
    )
    assert 'Not measured on both servers.' in text
    assert 'Connections reopened because a failure broke one: 1.' in text


def test_connection_costs_of_two_blocks_are_not_set_side_by_side(tmp_path: Path) -> None:
    """Each server's figure would be of another workload, so no table is drawn."""
    details = _pair()
    details[1]['connection_cost'] = {**details[1]['connection_cost'], 'block': 'meta.b/two'}
    text = _section(
        render(compare_sessions(_sessions(details)), tmp_path / 'differences'), 'Connection cost'
    )
    assert (
        'Not compared: the sessions measured it on different blocks or statements '
        '(`SELECT 1`, `meta.b/two`, `search.a/one`).'
    ) in text
    assert '| MySQL |' not in text
    assert 'Connections reopened because a failure broke one: none.' in text


def test_the_builds_table_shows_the_build_and_its_select_timed(tmp_path: Path) -> None:
    """Both parts are rows, each with its own figures."""
    text = _section(_rendered(tmp_path), 'Search builds, warm pass')
    rows = [
        [cell.strip() for cell in line.strip('|').split('|')]
        for line in text.splitlines()
        if line.startswith(f'| `{BUILD}` |')
    ]
    assert [row[1:4] for row in rows] == [['build', '20', '1'], ['select', '40', '1']]


def _session_file(path: Path, details: dict[str, Any], pool: int | None) -> Path:
    """Write a result file of one session, its environment recording `pool` if given."""
    settings = {} if pool is None else {'innodb_buffer_pool_size': pool}
    run = {
        'kind': RUN_KIND,
        'index': 0,
        'started_at': '2026-12-16T00:00:00+00:00',
        'load_average_1m': 0.5,
        'metrics': {},
        'samples': {},
        'details': details,
    }
    content = {'format': 1, 'environment': {'server_settings': settings}, 'runs': [run]}
    path.write_text(json.dumps(content), encoding='utf-8')
    return path


def _files(tmp_path: Path, pools: list[int | None]) -> list[Path]:
    """Write MySQL sessions run with `pools` and a PostgreSQL session recording none."""
    paths = [
        _session_file(tmp_path / f'mysql_{n}.json', _details('mysql', Path('m')), pool)
        for n, pool in enumerate(pools)
    ]
    return [*paths, _session_file(tmp_path / 'pg.json', _details('postgresql', Path('p')), None)]


def test_mysql_sessions_of_one_buffer_pool_are_compared(tmp_path: Path) -> None:
    """The PostgreSQL session records no pool, which is not a difference."""
    sessions = load_sessions(_files(tmp_path, [15 * GIB, 15 * GIB]))
    assert [dict(session.settings) for session in sessions[:2]] == [
        {'innodb_buffer_pool_size': 15 * GIB}
    ] * 2
    check_sessions(sessions)


@pytest.mark.parametrize(
    'pools', [[15 * GIB, 18 * GIB], [15 * GIB, None]], ids=['two-pools', 'one-unrecorded']
)
def test_mysql_sessions_of_two_buffer_pools_are_refused(
    tmp_path: Path, pools: list[int | None]
) -> None:
    """A pool is a different cache, so their timings are not of one server."""
    with pytest.raises(ResultError, match='the sessions differ in the MySQL server settings'):
        check_sessions(load_sessions(_files(tmp_path, pools)))
