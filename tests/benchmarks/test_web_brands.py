"""Web sessions of the two brands side by side, and what such a comparison refuses."""

from pathlib import Path
from typing import Any

import pytest

from benchmarks import compare, web_brands
from benchmarks.results import FORMAT_VERSION, ResultError

_LANDING = 'web.db-cold.landing.wall_s'
_COUNTER = 'web.db-cold.landing.server.Innodb_buffer_pool_reads'
_COPY = {'database': 'opus_port', 'schema': 'bench_x', 'layout': 'application', 'dump': 'd'}


def _result(
    brand: str, values: list[float], *, origin: str = 'copy', **changes: Any
) -> dict[str, Any]:
    """Return a web result of a brand whose runs hold one landing time each.

    A PostgreSQL result served a copy of ``bench_x``, or with `origin` ``import`` a schema
    an import built in ``opus_import_x``.
    """
    environment: dict[str, Any] = {
        'git_sha': 'abc',
        'git_dirty': False,
        'web_scenario_hash': 'h',
        'server_model': 'gunicorn gthread workers=4 threads=2 worker_connections=2',
        'concurrency_users': 64,
        'concurrency_only': False,
        'cold_states': ['db-cold', 'app-cold'],
        'warm_states': [],
        'cache_backend': 'memcached',
        'memcached_limit_maxbytes': 64,
        'server_memory_budget_bytes': 100,
        'server_scope_memory_max_bytes': 100,
        'served_schema': 'bench_x',
    }
    if brand == 'postgresql':
        copy = origin == 'copy'
        environment['copy'] = _COPY if copy else None
        environment['web_measurement'] = {
            'served_origin': origin,
            'served_database': _COPY['database'] if copy else 'opus_import_x',
        }
    environment.update(changes)
    runs = []
    for position, value in enumerate(values):
        metrics = {_LANDING: value}
        details: dict[str, Any] = {'memory_scope': {'memory_max_bytes': 100, 'peak_bytes': 90}}
        if brand == 'mysql':
            metrics[_COUNTER] = 5.0
        else:
            details['cold_start'] = {'web.db-cold.landing': {'cached_pages_after_eviction': 7}}
        runs.append(
            {
                'kind': 'web',
                'index': position + 1,
                'load_average_1m': 1.0,
                'metrics': metrics,
                'samples': {},
                'details': details,
            }
        )
    return {'format': FORMAT_VERSION, 'environment': environment, 'runs': runs}


def _path(brand: str, session: str) -> Path:
    """Return a result file's path: one session of one brand of a change's before side."""
    return Path(f'2026-12-18_PR-PGport_before_test_{brand}_{session}.json')


def _render(results: list[tuple[Path, dict[str, Any]]]) -> str:
    """Render the results with the summaries `benchmarks.compare` gives them."""
    return web_brands.render_brands(results, [compare.summarize(content) for _, content in results])


def test_each_brand_s_figure_sits_beside_the_other_s() -> None:
    """The ratio is PostgreSQL's over MySQL's; two sessions each can be judged apart."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [1.0, 1.0])),
        (_path('postgresql', 'p1'), _result('postgresql', [2.0, 2.0])),
        (_path('mysql', 'm2'), _result('mysql', [1.2, 1.2])),
        (_path('postgresql', 'p2'), _result('postgresql', [2.4, 2.4])),
    ]
    table = _render(results)
    assert f'| `{_LANDING}` | 1.1 | 2 | 18.2% | 2.2 | 2 | 18.2% | 2 | yes |' in table
    assert '1 web metrics are held by the mysql sessions alone:' in table
    assert '- `server.Innodb_buffer_pool_reads`: 1' in table
    # The sessions table carries each file's largest peak and its cold start's figure.
    assert (
        '| 2026-12-18_PR-PGport_before_test_postgresql_p1.json | postgresql copy | copy `bench_x` in `opus_port` | 2 |'
        in table
    )
    assert table.count('| 100 | 90 | 7 |') == 2


def test_one_session_of_a_brand_is_too_few_to_call_apart() -> None:
    """Its spread is its runs', and nothing says how far apart its sessions would fall."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [1.0, 2.0])),
        (_path('postgresql', 'p1'), _result('postgresql', [2.0, 2.0])),
    ]
    assert f'| `{_LANDING}` | 1.5 | 1 | 66.7% | 2 | 1 | 0.0% | 1.333 | too few sessions |' in (
        _render(results)
    )


def test_sessions_whose_ranges_overlap_are_not_apart() -> None:
    """The ranges of the sessions' figures, not their medians, decide."""
    assert web_brands.apart([1.0, 2.0], [1.5, 3.0]) == 'no'
    assert web_brands.apart([1.0, 2.0], [2.5, 3.0]) == 'yes'


def test_a_file_given_twice_is_refused() -> None:
    """Its sessions would count twice towards the figure and its spread."""
    mysql = (_path('mysql', 'm1'), _result('mysql', [1.0]))
    results = [mysql, (_path('postgresql', 'p1'), _result('postgresql', [2.0])), mysql]
    with pytest.raises(ResultError, match=r'a result file is given more than once: .*_mysql_m1'):
        _render(results)


def test_a_comparison_needs_both_brands() -> None:
    """Two MySQL sessions are a floor's business, not this one's."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [1.0])),
        (_path('mysql', 'm2'), _result('mysql', [1.0])),
    ]
    with pytest.raises(ResultError, match='needs a postgresql session'):
        _render(results)


def test_a_mysql_session_outside_its_memory_scope_is_refused() -> None:
    """It ran with the PostgreSQL server's budget unheld, so it is not on the same terms."""
    mysql = _result('mysql', [1.0])
    del mysql['environment']['server_scope_memory_max_bytes']
    results = [
        (_path('mysql', 'm1'), mysql),
        (_path('postgresql', 'p1'), _result('postgresql', [1.0])),
    ]
    with pytest.raises(ResultError, match='records no server_scope_memory_max_bytes'):
        _render(results)


@pytest.mark.parametrize(
    ('change', 'message'),
    [
        ({'git_sha': 'def'}, 'differ in git_sha'),
        ({'served_schema': 'bench_y'}, 'differ in served_schema'),
        ({'server_scope_memory_max_bytes': 99}, 'differ in server_scope_memory_max_bytes'),
    ],
    ids=['commit', 'schema', 'memory-limit'],
)
def test_sessions_that_differ_beyond_the_brand_are_refused(
    change: dict[str, Any], message: str
) -> None:
    """Each difference is named."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [1.0])),
        (_path('postgresql', 'p1'), _result('postgresql', [1.0], **change)),
    ]
    with pytest.raises(ResultError, match=message):
        _render(results)


def test_postgresql_sessions_of_two_copies_are_refused() -> None:
    """Two loads of one dump are still two copies, each with its own statistics."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [1.0])),
        (_path('postgresql', 'p1'), _result('postgresql', [1.0])),
        (_path('postgresql', 'p2'), _result('postgresql', [1.0], copy={**_COPY, 'dump': 'e'})),
    ]
    with pytest.raises(ResultError, match='served different copies'):
        _render(results)


def test_sessions_of_another_side_are_refused() -> None:
    """One change, one side, one scale."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [1.0])),
        (
            Path('2026-12-18_PR-PGport_after_test_postgresql_p1.json'),
            _result('postgresql', [1.0]),
        ),
    ]
    with pytest.raises(ResultError, match='not of the same change, side and scale'):
        _render(results)


def test_a_server_counter_is_counted_by_its_name() -> None:
    """Its state and scenario are set aside; any other metric is counted by its last part."""
    assert web_brands.metric_kind(_COUNTER) == 'server.Innodb_buffer_pool_reads'
    assert web_brands.metric_kind(_LANDING) == 'wall_s'


def _versioned(brand: str, version: str, values: list[float], **changes: Any) -> dict[str, Any]:
    """Return a web result of a brand that records its server's version."""
    return _result(brand, values, server_version=version, **changes)


_PG19 = '19.0'
_PG16 = '16.16 (Ubuntu 16.16-0ubuntu0.24.04.1)'


def test_a_server_is_named_by_its_brand_and_version() -> None:
    """The version's first word; a file that records none is its brand alone."""
    assert web_brands.server_name(
        _path('postgresql', 'p1'), _versioned('postgresql', _PG16, [1.0])
    ) == ('postgresql 16.16')
    assert web_brands.server_name(_path('mysql', 'm1'), _result('mysql', [1.0])) == 'mysql'


def test_two_postgresql_versions_are_set_side_by_side() -> None:
    """The first file's server is the baseline; each server's copy is its own load of one dump."""
    results = [
        (_path('postgresql', 'a19'), _versioned('postgresql', _PG19, [1.0, 1.0])),
        (
            _path('postgresql', 'a16'),
            _versioned('postgresql', _PG16, [2.0, 2.0], copy={**_COPY, 'database': 'opus_16'}),
        ),
        (_path('postgresql', 'b19'), _versioned('postgresql', _PG19, [1.2, 1.2])),
        (
            _path('postgresql', 'b16'),
            _versioned('postgresql', _PG16, [2.4, 2.4], copy={**_COPY, 'database': 'opus_16'}),
        ),
    ]
    table = _render(results)
    assert (
        '| Metric | postgresql 19.0 copy | sessions | spread | postgresql 16.16 copy | sessions | '
        'spread | postgresql 16.16 copy / postgresql 19.0 copy | apart |'
    ) in table
    assert f'| `{_LANDING}` | 1.1 | 2 | 18.2% | 2.2 | 2 | 18.2% | 2 | yes |' in table
    assert (
        '| 2026-12-18_PR-PGport_before_test_postgresql_a16.json | postgresql 16.16 copy |' in table
    )


def test_mysql_is_the_baseline_whichever_file_comes_first() -> None:
    """Against MySQL, the ratio is PostgreSQL's figure over MySQL's."""
    results = [
        (_path('postgresql', 'p1'), _versioned('postgresql', _PG16, [2.0])),
        (_path('mysql', 'm1'), _versioned('mysql', '8.0.46', [1.0])),
    ]
    table = _render(results)
    assert '| Metric | mysql 8.0.46 | sessions | spread | postgresql 16.16 copy |' in table
    assert f'| `{_LANDING}` | 1 | 1 | 0.0% | 2 | 1 | 0.0% | 2 | too few sessions |' in table


def test_a_third_server_is_refused() -> None:
    """MySQL and two PostgreSQL versions are two comparisons, not one."""
    results = [
        (_path('mysql', 'm1'), _versioned('mysql', '8.0.46', [1.0])),
        (_path('postgresql', 'a19'), _versioned('postgresql', _PG19, [1.0])),
        (_path('postgresql', 'a16'), _versioned('postgresql', _PG16, [1.0])),
    ]
    with pytest.raises(ResultError, match='two servers side by side, not 3'):
        _render(results)


def test_sessions_of_one_postgresql_version_alone_are_refused() -> None:
    """They are one server's sessions, which a floor compares."""
    results = [
        (_path('postgresql', 'a19'), _versioned('postgresql', _PG19, [1.0])),
        (_path('postgresql', 'b19'), _versioned('postgresql', _PG19, [1.0])),
    ]
    with pytest.raises(
        ResultError, match='needs a mysql or another postgresql version or origin session'
    ):
        _render(results)


def test_two_postgresql_versions_serving_loads_of_different_dumps_are_refused() -> None:
    """Each server holds its own copy, but both must be loads of one dump."""
    results = [
        (_path('postgresql', 'a19'), _versioned('postgresql', _PG19, [1.0])),
        (
            _path('postgresql', 'a16'),
            _versioned('postgresql', _PG16, [1.0], copy={**_COPY, 'dump': 'e'}),
        ),
    ]
    with pytest.raises(ResultError, match='copies of different dumps, layouts or schemas'):
        _render(results)


def _measured(brand: str, budget: int, top_level: int) -> dict[str, Any]:
    """Return a web result whose web runs were sized from `budget`, its top level saying `top_level`."""
    result = _result(brand, [1.0], server_memory_budget_bytes=top_level)
    postgresql = brand == 'postgresql'
    result['environment']['web_measurement'] = {
        'server_scope_memory_max_bytes': 100,
        'served_schema': 'bench_x',
        'served_origin': 'copy' if postgresql else None,
        'served_database': _COPY['database'] if postgresql else None,
        'copy': _COPY if postgresql else None,
        'server_memory_budget_bytes': budget,
    }
    return result


def test_the_budget_the_web_runs_record_is_compared_not_a_later_commands() -> None:
    """An import appended under the label rewrote the top level; the web runs are unchanged."""
    results = [
        (_path('mysql', 'm1'), _measured('mysql', 24, top_level=12)),
        (_path('postgresql', 'p1'), _measured('postgresql', 24, top_level=24)),
    ]
    assert f'| `{_LANDING}` |' in _render(results)


def test_web_runs_of_two_budgets_are_refused_whatever_the_top_level_says() -> None:
    """A later command that wrote one budget over both files does not make them comparable."""
    results = [
        (_path('mysql', 'm1'), _measured('mysql', 12, top_level=24)),
        (_path('postgresql', 'p1'), _measured('postgresql', 24, top_level=24)),
    ]
    with pytest.raises(
        ResultError,
        match=r'differ in server_memory_budget_bytes, as their web runs record it: '
        r'.*_mysql_m1\.json 12, .*_postgresql_p1\.json 24',
    ):
        _render(results)


@pytest.mark.parametrize(
    ('top_level', 'refused'), [(24, False), (12, True)], ids=['same', 'different']
)
def test_a_file_whose_web_runs_record_no_budget_is_compared_by_its_top_level(
    top_level: int, refused: bool
) -> None:
    """A file written before the web runs recorded theirs keeps its one budget."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [1.0], server_memory_budget_bytes=top_level)),
        (_path('postgresql', 'p1'), _measured('postgresql', 24, top_level=12)),
    ]
    if refused:
        with pytest.raises(ResultError, match='differ in server_memory_budget_bytes'):
            _render(results)
    else:
        assert f'| `{_LANDING}` |' in _render(results)


def _import_built(session: str, schema: str, values: list[float]) -> tuple[Path, dict[str, Any]]:
    """Return a PostgreSQL 16.16 session that served a schema an import built."""
    result = _versioned('postgresql', _PG16, values, origin='import', served_schema=schema)
    return _path('postgresql', session), result


def test_a_schema_an_import_built_is_set_beside_mysql_s_own() -> None:
    """Each import names its schema after its session; the table says what each served."""
    results = [
        (_path('mysql', 'm1'), _versioned('mysql', '8.0.46', [1.0], served_schema='bench_m')),
        _import_built('p1', 'bench_p', [2.0]),
    ]
    table = _render(results)
    assert '| Metric | mysql 8.0.46 | sessions | spread | postgresql 16.16 import-built |' in table
    assert '| mysql 8.0.46 | `bench_m` | 1 |' in table
    assert '| postgresql 16.16 import-built | import-built `bench_p` in `opus_import_x` |' in table


def test_a_copy_of_another_schema_than_mysql_served_is_refused() -> None:
    """A copy keeps its source's name, so another name is another import's copy."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [1.0], served_schema='bench_m')),
        (_path('postgresql', 'p1'), _result('postgresql', [1.0])),
    ]
    with pytest.raises(ResultError, match=r"differ in served_schema: \['bench_m', 'bench_x'\]"):
        _render(results)


def test_one_server_s_sessions_of_two_schemas_are_refused() -> None:
    """Each server's figure is of one schema."""
    results = [
        (_path('mysql', 'm1'), _versioned('mysql', '8.0.46', [1.0], served_schema='bench_m')),
        _import_built('p1', 'bench_p', [2.0]),
        _import_built('p2', 'bench_q', [2.0]),
    ]
    with pytest.raises(ResultError, match='import-built sessions served different schemas'):
        _render(results)


def test_one_postgresql_server_serving_both_origins_is_two_servers() -> None:
    """The schema an import built beside a copy on the same server, the first the baseline."""
    results = [
        _import_built('p1', 'bench_p', [2.0]),
        (_path('postgresql', 'c1'), _versioned('postgresql', _PG16, [1.0])),
    ]
    table = _render(results)
    assert (
        '| Metric | postgresql 16.16 import-built | sessions | spread | postgresql 16.16 copy |'
    ) in table
    assert f'| `{_LANDING}` | 2 | 1 | 0.0% | 1 | 1 | 0.0% | 0.5 | too few sessions |' in table


def test_one_postgresql_version_mixing_origins_beside_mysql_is_refused() -> None:
    """Beside another server, one version's sessions serve one kind of schema."""
    results = [
        (_path('mysql', 'm1'), _versioned('mysql', '8.0.46', [1.0], served_schema='bench_x')),
        _import_built('p1', 'bench_x', [2.0]),
        (_path('postgresql', 'c1'), _versioned('postgresql', _PG16, [1.0])),
    ]
    with pytest.raises(
        ResultError,
        match=r'the postgresql 16.16 sessions mix a schema an import built with a copy beside '
        r'another server: import-built: .*_p1\.json; copy: .*_c1\.json',
    ):
        _render(results)


def test_a_postgresql_session_that_records_no_origin_is_refused() -> None:
    """Nothing says whether it served a schema an import built or a copy."""
    postgresql = _result('postgresql', [1.0])
    del postgresql['environment']['web_measurement']
    results = [
        (_path('mysql', 'm1'), _result('mysql', [1.0])),
        (_path('postgresql', 'p1'), postgresql),
    ]
    with pytest.raises(ResultError, match='records no served_origin in its web_measurement'):
        _render(results)


def test_two_files_of_one_name_keep_a_budget_each() -> None:
    """Result files of two directories may share a name; neither's budget stands for both."""
    name = _path('mysql', 'm1').name
    results = [
        (Path('first') / name, _measured('mysql', 12, top_level=24)),
        (Path('second') / name, _measured('mysql', 24, top_level=24)),
    ]
    with pytest.raises(ResultError, match='differ in server_memory_budget_bytes'):
        web_brands.check_budgets(results)
