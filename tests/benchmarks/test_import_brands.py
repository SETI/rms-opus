"""Import sessions of the two brands side by side, and what such a comparison refuses."""

import json
from pathlib import Path
from typing import Any

import pytest

from benchmarks import compare, import_brands
from benchmarks.results import FORMAT_VERSION, ResultError

_WALL = 'import.wall_s'
_PHASE = 'import.phase.import_s'
_COUNTER = 'import.server.Innodb_rows_inserted'


def _result(brand: str, values: list[float], **changes: Any) -> dict[str, Any]:
    """Return an import result of a brand whose runs hold one wall time each."""
    environment: dict[str, Any] = {
        'git_sha': 'abc',
        'git_dirty': False,
        'import_scenario_hash': 'h',
        'import_holdings': ['/pds3', '/pds4'],
        'import_keys': {},
        'skipped_steps': [],
        'importers': None,
        'coordinator_importers': None,
        'server_memory_budget_bytes': 100,
        'import_measurement': {'server_scope_memory_max_bytes': 100},
        'server_version': '8.0.46' if brand == 'mysql' else '16.16 (Ubuntu)',
    }
    environment.update(changes)
    runs = []
    for position, value in enumerate(values):
        metrics = {_WALL: value, _PHASE: value / 2}
        details: dict[str, Any] = {'load_average_1m_at_end': 1.5}
        if brand == 'mysql':
            metrics[_COUNTER] = 5.0
        else:
            details['cold_starts'] = {'run': {'cached_pages_after_eviction': 7}}
        runs.append(
            {
                'kind': 'import',
                'index': position + 1,
                'load_average_1m': 1.0,
                'metrics': metrics,
                'samples': {},
                'details': details,
            }
        )
    runs.append(
        {
            'kind': 'import_warmup',
            'index': 0,
            'load_average_1m': 9.0,
            'metrics': {_WALL: 99.0},
            'samples': {},
            'details': {},
        }
    )
    return {'format': FORMAT_VERSION, 'environment': environment, 'runs': runs}


def _path(brand: str, session: str) -> Path:
    """Return a result file's path: one session of one brand of a change's after side."""
    return Path(f'2026-12-19_PR-PGimport_after_test_{brand}_{session}.json')


def _render(results: list[tuple[Path, dict[str, Any]]]) -> str:
    """Render the results with the summaries `benchmarks.compare` gives them."""
    return import_brands.render_brands(
        results, [compare.summarize(content) for _, content in results]
    )


def _alternating() -> list[tuple[Path, dict[str, Any]]]:
    """Return two sessions of each brand, alternating."""
    return [
        (_path('mysql', 'm1'), _result('mysql', [10.0])),
        (_path('postgresql', 'p1'), _result('postgresql', [20.0])),
        (_path('mysql', 'm2'), _result('mysql', [12.0])),
        (_path('postgresql', 'p2'), _result('postgresql', [24.0])),
    ]


def test_each_brands_wall_time_sits_beside_the_others() -> None:
    """The ratio is PostgreSQL's over MySQL's; two sessions each can be judged apart."""
    table = _render(_alternating())
    assert f'| `{_WALL}` | 11 | 2 | 18.2% | 22 | 2 | 18.2% | 2 | yes |' in table


def test_each_phase_has_its_own_line() -> None:
    """The phases both brands timed are set side by side below the headline."""
    table = _render(_alternating())
    assert f'| `{_PHASE}` | 5.5 | 2 | 18.2% | 11 | 2 | 18.2% | 2 | yes |' in table


def test_the_warm_up_is_not_compared() -> None:
    """Only the timed import runs enter the figures and the run counts."""
    table = _render(_alternating())
    assert '| 2026-12-19_PR-PGimport_after_test_postgresql_p1.json | postgresql 16.16 | 1 |' in (
        table
    )


def test_the_sessions_table_records_the_load_at_start_and_end() -> None:
    """Each session's load average is shown at its runs' start and end, and its cold starts."""
    table = _render(_alternating())
    assert '| 1.00 to 1.00 | 1.50 to 1.50 | 100 | 7 |' in table


def test_the_metrics_one_brand_alone_holds_are_counted() -> None:
    """MySQL's counters have no PostgreSQL line, and are counted instead."""
    table = _render(_alternating())
    assert '1 import metrics are held by the mysql 8.0.46 sessions alone:' in table


@pytest.mark.parametrize(
    'key',
    [
        'git_sha',
        'import_scenario_hash',
        'import_holdings',
        'import_keys',
        'server_memory_budget_bytes',
    ],
)
def test_sessions_differing_in_what_must_be_shared_are_refused(key: str) -> None:
    """Another commit, scenario, holdings, keys or budget is not a comparison of brands."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [10.0])),
        (_path('postgresql', 'p1'), _result('postgresql', [20.0], **{key: 'other'})),
    ]
    with pytest.raises(ResultError, match=f'the sessions differ in {key}'):
        _render(results)


def test_another_scale_is_refused() -> None:
    """A fixture session is not set beside a test session."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [10.0])),
        (
            Path('2026-12-19_PR-PGimport_after_fixture_postgresql_p1.json'),
            _result('postgresql', [20.0]),
        ),
    ]
    with pytest.raises(ResultError, match='is not of the same change, side and scale'):
        _render(results)


@pytest.mark.parametrize(
    ('measurement', 'refusal'),
    [
        (None, 'records no import_measurement'),
        ({'server_scope_memory_max_bytes': None}, 'holds imports held to no memory scope'),
    ],
)
def test_a_mysql_session_outside_its_scope_is_refused(
    measurement: dict[str, Any] | None, refusal: str
) -> None:
    """MySQL is compared only as timed with --memory-scope."""
    mysql = _result('mysql', [10.0])
    if measurement is None:
        del mysql['environment']['import_measurement']
    else:
        mysql['environment']['import_measurement'] = measurement
    results = [
        (_path('mysql', 'm1'), mysql),
        (_path('postgresql', 'p1'), _result('postgresql', [20.0])),
    ]
    with pytest.raises(ResultError, match=f'{refusal}.*bench_import --memory-scope'):
        _render(results)


@pytest.mark.parametrize('measurement', [None, [100], 100])
def test_a_measurement_that_is_no_object_is_refused(measurement: Any) -> None:
    """Both files recording one malformed entry are refused, not compared until they fail."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [10.0], import_measurement=measurement)),
        (_path('postgresql', 'p1'), _result('postgresql', [20.0], import_measurement=measurement)),
    ]
    with pytest.raises(ResultError, match=r'm1\.json records import_measurement as .*, not as an'):
        _render(results)


def test_a_scope_recorded_by_web_runs_alone_is_not_an_imports() -> None:
    """A file whose web runs record the scope, and whose imports record none, is refused."""
    mysql = _result('mysql', [10.0])
    del mysql['environment']['import_measurement']
    mysql['environment']['server_scope_memory_max_bytes'] = 100
    results = [
        (_path('mysql', 'm1'), mysql),
        (_path('postgresql', 'p1'), _result('postgresql', [20.0])),
    ]
    with pytest.raises(ResultError, match='records no import_measurement'):
        _render(results)


@pytest.mark.parametrize('kind', ['import_unfinalized', 'finalize'])
def test_only_full_imports_are_summarized(kind: str) -> None:
    """A session's unfinalized or finalize-only runs enter no figure, nor its run count."""
    results = _alternating()
    for _, content in results:
        content['runs'].append(
            {
                'kind': kind,
                'index': 9,
                'load_average_1m': 1.0,
                'metrics': {_WALL: 1000.0, _PHASE: 1000.0},
                'samples': {},
                'details': {'load_average_1m_at_end': 1.5},
            }
        )
    table = _render(results)
    assert f'| `{_WALL}` | 11 | 2 | 18.2% | 22 | 2 | 18.2% | 2 | yes |' in table
    assert f'| `{_PHASE}` | 5.5 | 2 | 18.2% | 11 | 2 | 18.2% | 2 | yes |' in table
    assert '| 2026-12-19_PR-PGimport_after_test_postgresql_p1.json | postgresql 16.16 | 1 |' in (
        table
    )


def test_files_holding_neither_kind_throughout_are_refused() -> None:
    """A file of web runs beside a file of import runs is no comparison of either."""
    web = _result('mysql', [10.0])
    for run in web['runs']:
        run['kind'] = 'web'
    results = [
        (_path('mysql', 'm1'), web),
        (_path('postgresql', 'p1'), _result('postgresql', [20.0])),
    ]
    with pytest.raises(ResultError, match='not every file holds web runs'):
        _render(results)


def test_the_command_line_sets_import_sessions_side_by_side(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``compare --brands`` reaches the import comparison."""
    paths = []
    for path, content in _alternating():
        written = tmp_path / path.name
        written.write_text(json.dumps(content), encoding='utf-8')
        paths.append(str(written))
    compare.main(['--brands', *paths])
    assert '### Headline' in capsys.readouterr().out


def _coordinated(brand: str, session: str, value: float, **changes: Any) -> tuple[Path, Any]:
    """Return a session of a brand whose imports ran under the coordinator's six importers."""
    return _path(brand, session), _result(brand, [value], coordinator_importers=6, **changes)


def test_coordinator_sessions_of_both_brands_under_one_limit_are_compared() -> None:
    """Imports under the coordinator are set side by side as one-process imports are."""
    table = _render([_coordinated('mysql', 'm1', 10.0), _coordinated('postgresql', 'p1', 20.0)])
    assert f'| `{_WALL}` | 10 | 1 |' in table


def test_coordinator_sessions_under_two_limits_are_refused() -> None:
    """The servers' scopes must hold them to one limit."""
    results = [
        _coordinated('mysql', 'm1', 10.0),
        _coordinated(
            'postgresql',
            'p1',
            20.0,
            import_measurement={'server_scope_memory_max_bytes': 50},
        ),
    ]
    with pytest.raises(ResultError, match='the sessions differ in import_measurement'):
        _render(results)


def test_a_coordinator_session_is_not_set_beside_a_one_process_session() -> None:
    """Imports under the coordinator and in one process are two ways of importing."""
    results = [
        _coordinated('mysql', 'm1', 10.0),
        (_path('postgresql', 'p1'), _result('postgresql', [20.0])),
    ]
    with pytest.raises(ResultError, match='the sessions differ in coordinator_importers'):
        _render(results)


def _pool(size: str) -> dict[str, Any]:
    """Return the server settings of a MySQL server with a buffer pool of `size` bytes."""
    return {'server_settings': {'innodb_buffer_pool_size': size, 'local_infile': 'ON'}}


def test_mysql_sessions_of_two_buffer_pool_sizes_are_refused() -> None:
    """One server's sessions ran with one buffer pool, or they are not one server's figures."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [10.0], **_pool('16106127360'))),
        (_path('mysql', 'm2'), _result('mysql', [12.0], **_pool('19327352832'))),
        (_path('postgresql', 'p1'), _result('postgresql', [20.0])),
    ]
    with pytest.raises(ResultError, match=r'the mysql 8\.0\.46 sessions ran with different server'):
        _render(results)


def test_a_buffer_pool_only_mysql_has_is_no_difference_between_the_brands() -> None:
    """PostgreSQL has no buffer pool setting, so MySQL's alone is no reason to refuse."""
    results = [
        (_path('mysql', 'm1'), _result('mysql', [10.0], **_pool('16106127360'))),
        (_path('postgresql', 'p1'), _result('postgresql', [20.0])),
    ]
    assert f'| `{_WALL}` | 10 | 1 |' in _render(results)
