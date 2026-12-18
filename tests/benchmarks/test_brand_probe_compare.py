"""Verdicts on rows, the timing arithmetic, and the Markdown, from hand-built sessions."""

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from benchmarks.bench_server import GIB
from benchmarks.brand_probe import compare_sessions, load_sessions, main, render, rows_verdict
from benchmarks.brand_probe._compare import (
    REQUIRED_DETAILS,
    Comparison,
    Observation,
    SessionRun,
    build_verdict,
    check_sessions,
)
from benchmarks.brand_probe._session import (
    BASELINE,
    COLD,
    RUN_KIND,
    WARM,
    block_seconds,
    kept_rows_name,
)
from benchmarks.brand_probe._timings import (
    SUMMARIZED_KIND,
    Figure,
    apart,
    comparable_units,
    figure,
    session_contents,
)
from benchmarks.compare import COMPARED_KINDS
from benchmarks.results import ResultError

READ = 'search.a/one#0'
BUILD = 'search.a/one#1'
OTHER = 'meta.b/two#0'
VARIANT = 'random_page_cost_1_1'
#: The changes that make a unit's rows different from the other brand's.
DIFFERENT = {'ordered': 'x', 'multiset': 'y'}
#: What each brand's cold start reports, and its limit.
COLD_FIGURES = {'mysql': 'buffer_pool_pages_data', 'postgresql': 'cached_pages_after_eviction'}
#: The share of each read's time each brand spends fetching.
FETCH_SHARES = {'mysql': 0.25, 'postgresql': 0.5}
Changes = Mapping[tuple[str, str], Mapping[str, Any]]


def _entry(tag: str, position: int, kind: str, **fields: Any) -> dict[str, Any]:
    """Return a statement's catalog entry."""
    entry: dict[str, Any] = {
        'tag': tag,
        'position': position,
        'kind': kind,
        'class': 'read',
        'outcome': 'translated',
        'reason': None,
        'detail': None,
        'rules': [],
        'flags': [],
        'timeout_ms': None,
        'order_by': True,
        'limit': False,
    }
    entry.update(fields)
    return entry


CATALOG = [
    _entry('search.a/one', 0, 'read'),
    _entry('search.a/one', 1, 'build', order_by=False),
    _entry('search.a/one', 2, 'refused', outcome='refused', reason='temporary_table', detail='x'),
    _entry('meta.b/two', 0, 'read', limit=True, timeout_ms=500),
    _entry('meta.b/two', 1, 'not_replayed', outcome='not_replayed', reason='session_state'),
]


def _units(scale: float, changes: Changes, fetch: float) -> dict[str, list[dict[str, Any]]]:
    """Return one execution's units per block, every time multiplied by ``scale``."""
    units: dict[str, list[dict[str, Any]]] = {
        'search.a/one': [
            {'key': READ, 'part': 'statement', 'seconds': 0.010, 'rows': 2, 'ordered': 'or'},
            {'key': BUILD, 'part': 'build', 'seconds': 0.020, 'inserted': 5},
            {'key': BUILD, 'part': 'select', 'seconds': 0.040, 'rows': 5, 'ordered': 'os'},
        ],
        'meta.b/two': [
            {'key': OTHER, 'part': 'statement', 'seconds': 0.005, 'rows': 1, 'ordered': 'oo'},
        ],
    }
    for block in units.values():
        for unit in block:
            unit['outcome'] = 'ok'
            unit['seconds'] *= scale
            share = fetch if 'ordered' in unit else 0.0
            unit['fetch_s'] = unit['seconds'] * share
            unit['execute_s'] = unit['seconds'] - unit['fetch_s']
            if 'ordered' in unit:
                unit['multiset'] = 'm' + unit['ordered']
            unit.update(changes.get((unit['key'], unit['part']), {}))
    return units


def _pass(
    scales: Sequence[float], changes: Changes, fetch: float, cold: Mapping[str, int] | None = None
) -> dict[str, Any]:
    """Return one pass's record: one execution per scale, a cold start before each block."""
    blocks: dict[str, Any] = {}
    for scale in scales:
        for tag, units in _units(scale, changes, fetch).items():
            executions = blocks.setdefault(tag, {'executions': []})['executions']
            executions.append({'seconds': block_seconds(units), 'units': units})
            if cold is not None:
                blocks[tag]['cold_start'] = dict(cold)
    return {
        'started_at': '2026-12-16T00:00:00+00:00',
        'load_average_1m': 0.5,
        'other_server_running': False,
        'blocks': blocks,
        'memory_scope': {'memory_max_bytes': GIB, 'peak_bytes': GIB // 2},
    }


def _details(
    brand: str,
    scratch: Path,
    scales: Sequence[float] = (1.0, 1.0),
    changes: Changes | None = None,
    variant: Changes | None = None,
    cold: int | None = None,
) -> dict[str, Any]:
    """Return a session's details: a warm pass, the variant when given, a cold pass when given."""
    fetch = FETCH_SHARES[brand]
    passes: dict[str, Any] = {WARM: {BASELINE: _pass(scales, changes or {}, fetch)}}
    if variant is not None:
        passes[WARM][VARIANT] = _pass(scales, variant, fetch)
    if cold is not None:
        cold_start = {COLD_FIGURES[brand]: cold}
        passes[COLD] = {BASELINE: _pass(scales[:1], changes or {}, fetch, cold_start)}
    details = {
        'brand': brand,
        'capture': 'queries.sql',
        'capture_sha256': 'c0',
        'copy': 'copy',
        'profile': 'copy/text_profile.json',
        'profile_sha256': 'p0',
        'database': 'opus_probe',
        'text_collation': 'C',
        'mysql_copy': 'reload' if brand == 'mysql' else None,
        'schema': 'bench_x_reload' if brand == 'mysql' else 'bench_x',
        'statements': CATALOG,
        'scratch_dir': str(scratch),
        'passes': passes,
        'variants': {VARIANT: {'random_page_cost': '1.1'}} if variant is not None else {},
        'warm_connection': 'kept',
        'memory_scope': {'cgroup': 'x.scope', 'memory_max_bytes': GIB, 'swap_max_bytes': 0},
        'cold_start_limit': {'figure': COLD_FIGURES[brand], 'limit': 2500},
        'connection_cost': _cost(1.0 if brand == 'mysql' else 4.0),
    }
    return details


def _cost(scale: float) -> dict[str, Any]:
    """Return a session's connection cost: three fresh connections, three block samples."""
    connection = {
        'connect_s': 0.001 * scale,
        'setup_s': 0.0002 * scale,
        'statement_s': 0.0001 * scale,
        'close_s': 0.0001 * scale,
        'seconds': 0.0014 * scale,
    }
    return {
        'statement': 'SELECT 1',
        'connections': [connection] * 3,
        'block': 'search.a/one',
        'block_fresh_s': [0.003 * scale, 0.004 * scale, 0.005 * scale],
        'block_kept_s': [0.002 * scale] * 3,
        'block_failures': 0,
    }


def _write(path: Path, details: Sequence[Mapping[str, Any]]) -> Path:
    """Write a result file holding one session per details given."""
    runs = [
        {
            'kind': RUN_KIND,
            'index': index,
            'started_at': '2026-12-16T00:00:00+00:00',
            'load_average_1m': 0.5,
            'metrics': {},
            'samples': {},
            'details': entry,
        }
        for index, entry in enumerate(details)
    ]
    path.write_text(json.dumps({'format': 1, 'environment': {}, 'runs': runs}), encoding='utf-8')
    return path


def _sessions(details: Sequence[Mapping[str, Any]]) -> list[SessionRun]:
    """Return sessions without a file behind them."""
    return [
        SessionRun(Path(f'{d["brand"]}_{number}.json'), 0, str(d['brand']), d, 'then', 0.5)
        for number, d in enumerate(details)
    ]


def _comparison(
    tmp_path: Path,
    *,
    mysql: int = 1,
    postgresql: int = 1,
    mysql_changes: Changes | None = None,
    **pg: Any,
) -> Comparison:
    """Compare equal sessions: MySQL's at scale 1.0, 1.1, ...; PostgreSQL's at 2.0, 2.2, ..."""
    details = [
        _details('mysql', tmp_path / 'm', (1.0 + 0.1 * n, 1.0 + 0.1 * n), mysql_changes)
        for n in range(mysql)
    ]
    details += [
        _details('postgresql', tmp_path / 'p', (2.0 + 0.2 * n, 2.0 + 0.2 * n), **pg)
        for n in range(postgresql)
    ]
    return compare_sessions(_sessions(details))


def _rendered(tmp_path: Path, **options: Any) -> str:
    """Render a comparison of equal sessions."""
    return render(_comparison(tmp_path, **options), tmp_path / 'differences')


def _section(text: str, heading: str) -> str:
    """Return a section of the Markdown: from its heading to the next."""
    start = text.index(f'## {heading}\n')
    end = text.find('\n## ', start + 1)
    return text[start:] if end < 0 else text[start:end]


def _table_row(text: str, first_cell: str) -> list[str]:
    """Return the cells of the first table row starting with a cell."""
    for line in text.splitlines():
        if line.startswith(f'| {first_cell} |'):
            return [cell.strip() for cell in line.strip('|').split('|')]
    raise AssertionError(f'no row {first_cell}')


def _observation(brand: str, record: Mapping[str, Any], pass_name: str = WARM) -> Observation:
    """Return one execution of a unit."""
    return Observation(0, brand, pass_name, BASELINE, 'search.a/one', 0, record)


def _read(ordered: str, multiset: str, rows: int = 2, outcome: str = 'ok') -> dict[str, Any]:
    """Return a read's record."""
    return {
        'key': READ,
        'part': 'statement',
        'outcome': outcome,
        'rows': rows,
        'ordered': ordered,
        'multiset': multiset,
        'error': None if outcome == 'ok' else f'it was {outcome}',
    }


def _verdict(
    mysql: Sequence[dict[str, Any]], postgresql: Sequence[dict[str, Any]], **entry: Any
) -> tuple[str, str]:
    """Judge a read and return its verdict and reason."""
    verdict = rows_verdict(
        [_observation('mysql', r) for r in mysql],
        [_observation('postgresql', r) for r in postgresql],
        _entry('search.a/one', 0, 'read', **entry),
    )
    return verdict.verdict, verdict.reason


def test_the_synthetic_run_kind_is_one_benchmarks_compare_summarizes() -> None:
    """The per-session timings are read by `compare.summarize` only while it compares db runs."""
    assert SUMMARIZED_KIND in COMPARED_KINDS


def test_rows_in_one_order_are_equal() -> None:
    """Every execution of both brands returned the same rows in the same order."""
    assert _verdict([_read('a', 'm')], [_read('a', 'm')]) == ('equal', '')


@pytest.mark.parametrize(
    ('entry', 'reason'),
    [
        ({'order_by': False}, 'no_order_by'),
        ({'flags': ['order_may_differ']}, 'order_may_differ'),
        ({}, 'neither'),
    ],
    ids=['no-order-by', 'flagged', 'neither'],
)
def test_rows_in_another_order_are_equal_unordered_with_a_reason(
    entry: dict[str, Any], reason: str
) -> None:
    """An order the statement does not fix explains the difference; neither is a finding."""
    assert _verdict([_read('a', 'm')], [_read('b', 'm')], **entry) == ('equal_unordered', reason)


@pytest.mark.parametrize(
    ('limit', 'reason'), [(True, 'limit'), (False, 'no_limit')], ids=['limit', 'no-limit']
)
def test_other_rows_are_different_with_whether_a_limit_chose_them(limit: bool, reason: str) -> None:
    """A limit over an order that is not total may pick other rows."""
    assert _verdict([_read('a', 'm')], [_read('b', 'n')], limit=limit) == ('different', reason)


def test_a_brand_without_a_successful_execution_is_missing() -> None:
    """Nothing can be judged from one side."""
    assert _verdict([_read('a', 'm')], []) == ('missing', 'no successful execution on postgresql')


def test_a_failure_on_one_side_names_its_kind_and_where() -> None:
    """A timeout is a timeout, not an error, and the rows that did come back are kept."""
    verdict = _verdict([_read('a', 'm')], [_read('a', 'm'), _read('', '', 0, 'timeout')])
    assert verdict == ('timeout', 'rows equal; failed on postgresql in warm')


def test_an_error_outranks_a_timeout() -> None:
    """A unit that both timed out and failed is an error."""
    mysql = [_read('', '', 0, 'timeout')]
    postgresql = [_read('a', 'm'), _read('', '', 0, 'error')]
    assert _verdict(mysql, postgresql)[0] == 'error'


def _failed_cold() -> Any:
    """Return the verdict on a read that timed out in the cold pass alone."""
    return rows_verdict(
        [
            _observation('mysql', _read('a', 'm')),
            _observation('mysql', _read('', '', 0, 'timeout'), COLD),
        ],
        [_observation('postgresql', _read('a', 'm'))],
        _entry('search.a/one', 0, 'read'),
    )


def test_a_unit_that_failed_in_one_pass_is_still_compared_in_the_other() -> None:
    """A cold-pass timeout does not take the statement out of the warm comparison."""
    verdict = _failed_cold()
    assert (verdict.comparable_in(WARM), verdict.comparable_in(COLD)) == (True, False)


def test_a_unit_s_verdict_is_given_per_pass() -> None:
    """Its failure in one pass is its verdict there; elsewhere its rows'."""
    verdict = _failed_cold()
    assert (verdict.verdict_in(WARM), verdict.verdict_in(COLD)) == ('equal', 'timeout')


def test_a_brand_whose_executions_disagree_is_unstable() -> None:
    """Rows that change between executions of one brand are named."""
    verdict = rows_verdict(
        [_observation('mysql', _read('a', 'm')), _observation('mysql', _read('b', 'm'))],
        [_observation('postgresql', _read('a', 'm'))],
        _entry('search.a/one', 0, 'read', order_by=False),
    )
    assert verdict.unstable == ('mysql',)


def _build(inserted: int, outcome: str = 'ok') -> dict[str, Any]:
    """Return a build's record."""
    return {'key': BUILD, 'part': 'build', 'outcome': outcome, 'inserted': inserted, 'error': None}


def test_a_build_inserting_other_counts_is_different() -> None:
    """Equal SELECT rows but different inserts mean the builds differ."""
    verdict = build_verdict(
        rows_verdict(
            [_observation('mysql', _read('a', 'm'))],
            [_observation('postgresql', _read('a', 'm'))],
            {},
        ),
        [_observation('mysql', _build(5))],
        [_observation('postgresql', _build(6))],
    )
    assert (verdict.verdict, verdict.reason, dict(verdict.rows)) == (
        'different',
        'inserted rows differ',
        {'mysql': (5,), 'postgresql': (6,)},
    )


def test_a_failed_build_is_not_compared() -> None:
    """The build's own failure joins its SELECT's verdict."""
    select = rows_verdict(
        [_observation('mysql', _read('a', 'm'))], [_observation('postgresql', _read('a', 'm'))], {}
    )
    verdict = build_verdict(
        select, [_observation('mysql', _build(5))], [_observation('postgresql', _build(0, 'error'))]
    )
    assert (verdict.verdict, verdict.comparable_in(WARM)) == ('error', False)


def _pair() -> list[dict[str, Any]]:
    """Return a MySQL and a PostgreSQL session's details that may be compared."""
    return [_details('mysql', Path('m')), _details('postgresql', Path('p'))]


def test_sessions_of_one_brand_alone_are_refused() -> None:
    """A comparison needs both brands."""
    with pytest.raises(ResultError, match='no postgresql session was given'):
        check_sessions(_sessions([_details('mysql', Path('m'))]))


@pytest.mark.parametrize('key', REQUIRED_DETAILS)
def test_a_session_lacking_what_a_comparison_needs_is_refused(key: str) -> None:
    """A result file from before a session recorded it is named, not guessed at."""
    details = _pair()
    del details[1][key]
    with pytest.raises(ResultError, match=f'postgresql_1.json\\[0\\] records no {key}'):
        check_sessions(_sessions(details))


@pytest.mark.parametrize(
    ('key', 'value', 'message'),
    [
        ('capture_sha256', 'c1', 'differ in capture_sha256'),
        ('copy', 'other', 'differ in copy'),
        ('profile_sha256', 'p1', 'differ in profile_sha256'),
        ('warm_connection', 'fresh', 'differ in warm_connection'),
    ],
    ids=['capture', 'copy', 'profile', 'connection'],
)
def test_sessions_that_measured_different_things_are_refused(
    key: str, value: str, message: str
) -> None:
    """Different statements, rows or connections are not set side by side."""
    details = _pair()
    details[1][key] = value
    with pytest.raises(ResultError, match=message):
        check_sessions(_sessions(details))


@pytest.mark.parametrize(
    ('key', 'value', 'message'),
    [
        ('database', 'opus_probe_ci', 'differ in database'),
        ('text_collation', 'und-x-icu', 'differ in text collation'),
    ],
    ids=['database', 'collation'],
)
def test_postgresql_sessions_on_two_databases_are_refused(
    key: str, value: str, message: str
) -> None:
    """Two databases, or two text orders, are not one PostgreSQL figure."""
    details = [*_pair(), _details('postgresql', Path('p'))]
    details[2][key] = value
    with pytest.raises(ResultError, match=message):
        check_sessions(_sessions(details))


def test_a_mysql_session_may_have_read_another_databases_verification() -> None:
    """The PostgreSQL database a MySQL session's copy was verified with is not what it timed."""
    details = _pair()
    details[0].update(database='opus_probe', text_collation='C')
    details[1].update(database='opus_probe_coll', text_collation='en_US.utf8')
    check_sessions(_sessions(details))


def test_sessions_under_different_memory_limits_are_refused() -> None:
    """Each server is held to the one budget, read from its running scope."""
    details = _pair()
    details[1]['memory_scope'] = {**details[1]['memory_scope'], 'memory_max_bytes': 2 * GIB}
    with pytest.raises(ResultError, match=r'differ in memory limit \(memory.max'):
        check_sessions(_sessions(details))


def test_mysql_sessions_on_two_copies_are_refused() -> None:
    """The reload and the import-built schema are not one MySQL figure."""
    details = [*_pair(), _details('mysql', Path('m'))]
    details[2]['mysql_copy'] = 'source'
    with pytest.raises(ResultError, match='differ in the MySQL copy timed'):
        check_sessions(_sessions(details))


def test_the_connection_cost_has_a_table_of_its_own(tmp_path: Path) -> None:
    """Medians per server, the block fresh against kept, and nothing reopened."""
    text = _section(_rendered(tmp_path), 'Connection cost')
    assert _table_row(text, 'MySQL') == [
        'MySQL',
        '1',
        '1.4',
        '1',
        '0.2',
        '0.1',
        '0.1',
        '`search.a/one`',
        '4',
        '2',
        '2',
    ]
    assert _table_row(text, 'PostgreSQL')[2] == '5.6'
    assert 'Connections reopened because a failure broke one: none.' in text
    assert 'Transactions found open after a block and rolled back: none.' in text


def test_a_connection_cost_measured_on_one_server_only_is_said(tmp_path: Path) -> None:
    """Nothing is set beside a missing figure."""
    details = _pair()
    del details[1]['connection_cost']
    text = render(compare_sessions(_sessions(details)), tmp_path / 'differences')
    assert '## Connection cost\n\nNot measured on both servers.' in text


def test_a_reconnection_is_listed(tmp_path: Path) -> None:
    """A failure that broke a connection is named with its pass and unit."""
    details = _pair()
    details[1]['passes'][WARM][BASELINE]['connections'] = {
        'opened': 2,
        'reconnected': [
            {'block': 'search.a/one', 'key': READ, 'part': 'statement', 'error': 'gone'}
        ],
        'transactions_rolled_back': [],
    }
    text = render(compare_sessions(_sessions(details)), tmp_path / 'differences')
    assert 'Connections reopened because a failure broke one: 1.' in text
    assert f'- postgresql_1.json[0] warm baseline: `{READ}` statement: gone' in text


def test_a_result_file_without_a_session_is_refused(tmp_path: Path) -> None:
    """A result file of another kind is named."""
    path = _write(tmp_path / 'x.json', [])
    with pytest.raises(ResultError, match='holds no brand_probe run'):
        load_sessions([path])


def test_every_session_of_a_file_is_read(tmp_path: Path) -> None:
    """A file appended to twice holds two sessions."""
    details = _details('mysql', tmp_path)
    path = _write(tmp_path / 'm.json', [details, details])
    assert [session.name for session in load_sessions([path])] == ['m.json[0]', 'm.json[1]']


def _mysql_block(comparison: Comparison) -> Figure:
    """Return MySQL's figure for the search block in the warm pass."""
    comparable = comparable_units(comparison, WARM, [BASELINE])
    found = figure(
        session_contents(comparison, 'mysql', WARM, BASELINE, comparable), 'block.search.a/one'
    )
    assert found is not None
    return found


def test_a_brand_s_figure_is_the_median_of_its_sessions_with_their_spread_and_range(
    tmp_path: Path,
) -> None:
    """Two MySQL sessions at 30 ms and 33 ms give 31.5 ms, a spread of 3 / 31.5, and both ends."""
    found = _mysql_block(_comparison(tmp_path, mysql=2))
    assert (found.center, found.spread, found.sessions, found.low, found.high) == pytest.approx(
        (0.0315, 0.003 / 0.0315, 2, 0.030, 0.033)
    )


def test_one_session_has_no_spread(tmp_path: Path) -> None:
    """A spread needs two sessions."""
    assert _mysql_block(_comparison(tmp_path)).spread is None


def _figure(low: float, high: float, sessions: int = 2) -> Figure:
    """Return a figure of a range of session medians."""
    return Figure(center=(low + high) / 2, spread=None, sessions=sessions, low=low, high=high)


@pytest.mark.parametrize(
    ('mine', 'theirs', 'expected'),
    [
        (_figure(1.0, 2.0), _figure(3.0, 4.0), True),
        (_figure(3.0, 4.0), _figure(1.0, 2.0), True),
        (_figure(1.0, 3.0), _figure(3.0, 4.0), False),
        (_figure(1.0, 2.0), _figure(3.0, 4.0, sessions=1), None),
        (_figure(1.0, 2.0), None, None),
    ],
    ids=['below', 'above', 'touching', 'one-session', 'missing'],
)
def test_two_figures_are_apart_when_their_session_ranges_do_not_overlap(
    mine: Figure, theirs: Figure | None, expected: bool | None
) -> None:
    """Each side's own range is its noise; with one session there is none to judge by."""
    assert apart(mine, theirs) is expected


def test_a_statement_that_differs_is_left_out_of_its_block(tmp_path: Path) -> None:
    """Only the comparable units are timed: the block is its build alone."""
    comparison = _comparison(tmp_path, changes={(READ, 'statement'): DIFFERENT})
    assert comparable_units(comparison, WARM, [BASELINE])['search.a/one'] == {
        (BUILD, 'build'),
        (BUILD, 'select'),
    }


def _warm_blocks(text: str) -> str:
    """Return the warm pass's block table."""
    return _section(text, 'Blocks, warm pass')


def test_the_block_table_shows_both_brands_their_sessions_and_their_ratio(tmp_path: Path) -> None:
    """The block's figure is its read and its build, not the SELECT alone."""
    row = _table_row(_warm_blocks(_rendered(tmp_path)), '`search.a/one`')
    assert row[1:10] == [
        '2 of 2 (0 left out)',
        '30',
        '1',
        '-',
        '60',
        '1',
        '-',
        '2',
        'too few sessions',
    ]


def test_ranges_that_do_not_overlap_are_apart(tmp_path: Path) -> None:
    """MySQL's sessions at 30 and 33 ms, PostgreSQL's at 60 and 66 ms."""
    text = _rendered(tmp_path, mysql=2, postgresql=2)
    row = _table_row(_warm_blocks(text), '`search.a/one`')
    assert (row[3], row[4], row[6], row[7], row[9]) == ('2', '+9.5%', '2', '+9.5%', 'yes')


def test_unequal_session_counts_are_shown_beside_each_figure(tmp_path: Path) -> None:
    """Two MySQL sessions and one PostgreSQL session: each figure says what it rests on."""
    row = _table_row(_warm_blocks(_rendered(tmp_path, mysql=2)), '`search.a/one`')
    assert (row[3], row[6], row[9]) == ('2', '1', 'too few sessions')


def test_the_baseline_and_a_variant_are_named_apart(tmp_path: Path) -> None:
    """No column of a variant could be read as the server as configured."""
    header = _warm_blocks(_rendered(tmp_path, variant={})).splitlines()[2]
    assert [cell.strip() for cell in header.strip('|').split('|')][5:] == [
        'PostgreSQL as configured (ms)',
        'PostgreSQL as configured sessions',
        'PostgreSQL as configured spread',
        'PostgreSQL as configured / MySQL',
        'Apart',
        f'PostgreSQL variant {VARIANT} (ms)',
        f'PostgreSQL variant {VARIANT} sessions',
        f'PostgreSQL variant {VARIANT} / MySQL',
    ]


def test_the_variants_are_listed_with_their_settings(tmp_path: Path) -> None:
    """What a variant changes is said once, beside what the baseline is."""
    text = _section(
        _rendered(tmp_path, variant={}), 'PostgreSQL as configured, and its planner variants'
    )
    assert _table_row(text, f'variant {VARIANT}') == [
        f'variant {VARIANT}',
        '`random_page_cost = 1.1`',
        'warm',
    ]


def test_the_block_table_says_how_many_statements_were_left_out(tmp_path: Path) -> None:
    """A statement whose rows differ is counted out of its block."""
    text = _rendered(tmp_path, changes={(READ, 'statement'): DIFFERENT})
    assert _table_row(_warm_blocks(text), '`search.a/one`')[1] == '1 of 2 (1 left out)'


def test_the_builds_table_shows_the_build_and_its_select(tmp_path: Path) -> None:
    """The build and its SELECT alone are each compared."""
    text = _section(_rendered(tmp_path), 'Search builds, warm pass')
    assert _table_row(text, f'`{BUILD}`')[:2] == [f'`{BUILD}`', 'build']


def _families(text: str) -> str:
    """Return the warm pass's family table."""
    return _section(text, 'Totals by scenario family, warm pass')


def test_the_families_are_totaled_with_their_counts(tmp_path: Path) -> None:
    """A family is the sum of its blocks, and says how many statements it counts."""
    row = _table_row(_families(_rendered(tmp_path)), 'search')
    assert row[1:6] == ['1', '2 of 2 (0 left out)', '30', '1', '-']


def test_a_family_counts_the_statements_left_out_of_its_blocks(tmp_path: Path) -> None:
    """The family total covers what its blocks cover, and says so."""
    text = _rendered(tmp_path, changes={(READ, 'statement'): DIFFERENT})
    assert _table_row(_families(text), 'search')[2] == '1 of 2 (1 left out)'


def test_one_session_per_brand_is_said_plainly(tmp_path: Path) -> None:
    """With one session there is no spread and no verdict on noise, and the text says so."""
    lines = _rendered(tmp_path).splitlines()
    assert [line for line in lines if line.startswith('There is one')] == [
        'There is one MySQL and one PostgreSQL session, so their figures have no spread, and '
        'the column "Apart" says "too few sessions" rather than whether the two servers differ '
        'by more than either differs from itself.'
    ]


def test_two_sessions_per_brand_say_nothing_of_too_few(tmp_path: Path) -> None:
    """The spreads and the verdict fill their columns."""
    lines = _rendered(tmp_path, mysql=2, postgresql=2).splitlines()
    assert [line for line in lines if line.startswith('There is one')] == []


def test_the_variant_has_columns_of_its_own_in_the_warm_pass(tmp_path: Path) -> None:
    """The variant's figure, sessions and ratio follow the server as configured."""
    text = _rendered(tmp_path, variant={})
    assert _table_row(_warm_blocks(text), '`search.a/one`')[10:] == ['60', '1', '2']


def test_a_variant_that_changes_what_is_compared_shows_a_dash(tmp_path: Path) -> None:
    """Under the variant the read differs, so its block total would time other statements."""
    text = _rendered(tmp_path, variant={(READ, 'statement'): DIFFERENT})
    assert _table_row(_warm_blocks(text), '`search.a/one`')[10:] == ['-', '0', '-']


def test_the_fetch_share_of_each_family_is_shown(tmp_path: Path) -> None:
    """Of the compared time, the part spent fetching rows, per server."""
    text = _section(_rendered(tmp_path), 'Share of the warm time spent fetching rows')
    assert (_table_row(text, 'search'), _table_row(text, 'meta')) == (
        ['search', '8%', '17%'],
        ['meta', '25%', '50%'],
    )


def _left_out(text: str) -> str:
    """Return the warm pass's table of statements left out."""
    return _section(text, 'Statements left out of the sums, warm pass')


def test_nothing_left_out_is_said(tmp_path: Path) -> None:
    """Rather than an empty table."""
    text = _left_out(_rendered(tmp_path))
    assert "None: every executed statement is in both servers' sums." in text


def test_a_statement_that_timed_out_is_listed_with_its_limit(tmp_path: Path) -> None:
    """The server that ran it shows its time; the one that timed out, the limit."""
    timeout = {(OTHER, 'statement'): {'outcome': 'timeout', 'error': 'canceled'}}
    text = _left_out(_rendered(tmp_path, changes=timeout))
    assert _table_row(text, f'`{OTHER}`') == [
        f'`{OTHER}`',
        'statement',
        'as configured',
        'timeout',
        'rows missing no successful execution on postgresql; failed on postgresql in warm',
        '5 ms',
        'timeout at 500 ms (2 of 2)',
    ]


def test_a_statement_that_failed_is_listed_with_its_error_class(tmp_path: Path) -> None:
    """The failure's class says what went wrong, beside the other server's time."""
    error = {'outcome': 'error', 'error': 'unknown column', 'error_class': 'OperationalError 1054'}
    text = _left_out(_rendered(tmp_path, mysql_changes={(READ, 'statement'): error}))
    assert _table_row(text, f'`{READ}`')[5:] == [
        'error OperationalError 1054 (2 of 2)',
        '20 ms',
    ]


def test_a_statement_whose_rows_differ_is_listed_with_both_times(tmp_path: Path) -> None:
    """Both servers ran it; its rows are what keep it out."""
    text = _left_out(_rendered(tmp_path, changes={(READ, 'statement'): DIFFERENT}))
    assert _table_row(text, f'`{READ}`')[3:] == ['different', 'no_limit', '10 ms', '20 ms']


def _verdicts(text: str) -> str:
    """Return the table of statements by verdict."""
    return _section(text, 'Statements by verdict')


def test_the_verdicts_are_counted_per_pass_and_run(tmp_path: Path) -> None:
    """Each statement once, a build by its own verdict, under each PostgreSQL run."""
    text = _verdicts(_rendered(tmp_path, variant={(READ, 'statement'): DIFFERENT}))
    assert text.splitlines()[4:8] == [
        '| Pass | PostgreSQL | different | equal |',
        '|---|---|---|---|',
        '| warm | as configured | 0 | 3 |',
        f'| warm | variant {VARIANT} | 1 | 2 |',
    ]


def test_equal_unordered_is_counted_by_reason(tmp_path: Path) -> None:
    """A reason of ``neither`` is a finding, so it is counted apart."""
    text = _verdicts(_rendered(tmp_path, changes={(OTHER, 'statement'): {'ordered': 'x'}}))
    assert _table_row(text, 'warm') == ['warm', 'as configured', '2', '1', '1']


def _not_equal(text: str) -> str:
    """Return the table of statements not equal."""
    return _section(text, 'Statements not equal')


def test_equal_rows_leave_the_list_of_statements_not_equal_empty(tmp_path: Path) -> None:
    """The list says so rather than showing an empty table."""
    text = _not_equal(_rendered(tmp_path))
    assert 'Every compared statement returned equal rows in equal order.' in text.splitlines()


def test_a_statement_not_equal_is_listed_with_its_pass_and_reason(tmp_path: Path) -> None:
    """The pass, the verdict, its reason and both brands' row counts are listed."""
    text = _not_equal(_rendered(tmp_path, changes={(OTHER, 'statement'): {'ordered': 'x'}}))
    assert _table_row(text, 'warm')[:8] == [
        'warm',
        f'`{OTHER}`',
        'statement',
        'as configured',
        'equal_unordered',
        'neither',
        '1 / 1',
        '-',
    ]


def _sessions_table(text: str) -> list[str]:
    """Return the MySQL session's row of the sessions table."""
    return _table_row(text, '`mysql_0.json[0]`')


def test_the_session_table_shows_the_copy_the_limit_and_the_peak(tmp_path: Path) -> None:
    """Each session's MySQL copy, memory limit and largest peak, in GiB."""
    row = _sessions_table(_rendered(tmp_path))
    assert row[4:] == [
        'warm (as configured)',
        'no',
        'reload (`bench_x_reload`)',
        '1.00',
        '0.50',
        '-',
    ]


def test_the_session_table_shows_the_least_cold_start(tmp_path: Path) -> None:
    """The largest value the cold-start figure took, beside its limit."""
    details = [_details('mysql', tmp_path / 'm', cold=1161), _details('postgresql', tmp_path / 'p')]
    text = render(compare_sessions(_sessions(details)), tmp_path / 'differences')
    assert _sessions_table(text)[-1] == '1161 buffer_pool_pages_data (limit 2500)'


def test_the_header_names_the_database_the_collation_and_the_mysql_copy(tmp_path: Path) -> None:
    """What the text comparison and the MySQL figures were measured on."""
    assert (
        'PostgreSQL database `opus_probe`, its text columns collated `C`; MySQL timed on the '
        "copy's reload schema." in _rendered(tmp_path)
    )


def test_refusals_are_listed_one_by_one(tmp_path: Path) -> None:
    """Each refused statement is listed with the translator's reason and detail."""
    row = _table_row(_rendered(tmp_path), '`search.a/one#2`')
    assert row == ['`search.a/one#2`', 'temporary_table', 'x']


def test_statements_not_replayed_are_counted_by_reason(tmp_path: Path) -> None:
    """Statements not replayed are counted, not listed."""
    row = _table_row(_rendered(tmp_path), 'session_state')
    assert row == ['session_state', '1']


def _keep(directory: Path, key: str, part: str, variant: str, rows: Sequence[str]) -> None:
    """Write a session's kept rows of one unit."""
    path = directory / 'rows' / kept_rows_name(key, part, variant)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(f'{row}\n' for row in rows), encoding='utf-8')


def test_rows_that_differ_are_written_beside_the_comparison(tmp_path: Path) -> None:
    """The first rows that differ, from each brand's kept rows."""
    _keep(tmp_path / 'm', OTHER, 'statement', BASELINE, ['[1]', '[2]'])
    _keep(tmp_path / 'p', OTHER, 'statement', BASELINE, ['[1]', '[3]'])
    _rendered(tmp_path, changes={(OTHER, 'statement'): DIFFERENT})
    written = (tmp_path / 'differences' / 'meta.b__two#0.statement.baseline.txt').read_text()
    assert written.splitlines()[4:8] == [
        'Positions at which the kept rows differ, in the order returned:',
        '  row 1',
        '    mysql:      [2]',
        '    postgresql: [3]',
    ]


def test_compare_prints_the_comparison_of_result_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command reads the files and prints the Markdown."""
    mysql = _write(tmp_path / 'm.json', [_details('mysql', tmp_path / 'm')])
    postgresql = _write(tmp_path / 'p.json', [_details('postgresql', tmp_path / 'p')])
    status = main(['compare', str(mysql), str(postgresql), '--differences', str(tmp_path / 'd')])
    assert status == 0
    assert capsys.readouterr().out.startswith('# MySQL and PostgreSQL, statement by statement')


def test_compare_refuses_files_of_one_brand(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The refusal is a message and a failing status."""
    mysql = _write(tmp_path / 'm.json', [_details('mysql', tmp_path / 'm')])
    status = main(['compare', str(mysql)])
    assert status == 1
    assert 'no postgresql session was given' in capsys.readouterr().err
