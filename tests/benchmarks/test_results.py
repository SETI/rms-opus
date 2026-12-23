"""The result-file schema, its labels, and the statistics every comparison rests on."""

import ast
import json
import math
import re
from pathlib import Path
from typing import Any

import pytest

from benchmarks import results
from benchmarks.results import Label, ResultError


def _run(kind: str = 'web', **metrics: float) -> dict[str, Any]:
    """Return a run of one kind holding the given metrics."""
    run = results.new_run(kind)
    run['metrics'].update(metrics)
    return run


def test_a_label_names_its_file_and_reads_back() -> None:
    """Every part of a label survives the trip through its file name."""
    label = results.make_label(
        pr='PR-00', side='before', scale='test', session='a', date='2026-11-03'
    )
    assert label.file_name == '2026-11-03_PR-00_before_test_mysql_a.json'
    assert results.parse_label(label.file_name) == label


def test_a_postgresql_label_names_its_file_and_reads_back() -> None:
    """A label of the second brand survives the trip through its file name."""
    label = results.make_label(
        pr='PR-00', side='before', scale='test', session='a', date='2026-11-03', brand='postgresql'
    )
    assert label.file_name == '2026-11-03_PR-00_before_test_postgresql_a.json'
    assert results.parse_label(label.file_name) == label


def test_a_label_of_an_unknown_brand_is_refused() -> None:
    """A brand outside `BRANDS` cannot be read back, so it is not made."""
    with pytest.raises(ResultError, match='is not a result file name'):
        results.make_label(pr='PR-00', side='before', scale='test', session='a', brand='oracle')


@pytest.mark.parametrize(
    'name',
    [
        '2026-11-03_PR-00_middle_test_mysql_a.json',
        '2026-11-03_PR-00_before_huge_mysql_a.json',
        '2026-11-03_PR-00_before_test_oracle_a.json',
        '2026-11-03_PR-00_before_test_mysql_a-b.json',
        '2026-11-03_PR-00_floors_test_mysql.json',
    ],
    ids=['side', 'scale', 'brand', 'session', 'floors-file'],
)
def test_a_name_that_is_not_a_result_file_is_refused(name: str) -> None:
    """A name with any part outside its set is not read as a label."""
    with pytest.raises(ResultError, match='is not a result file name'):
        results.parse_label(name)


def test_a_label_with_an_unreadable_part_is_refused() -> None:
    """A label is checked as it is made, not when its file is next read."""
    with pytest.raises(ResultError, match='is not a result file name'):
        results.make_label(pr='PR-00', side='before', scale='test', session='a b')


@pytest.mark.parametrize(
    ('values', 'expected'),
    [
        ([2.0], 0.0),
        ([2.0, 2.0, 2.0], 0.0),
        ([1.0, 2.0, 3.0], 1.0),
        ([10.0, 11.0, 12.0, 13.0], 3.0 / 11.5),
        ([0.0, 0.0, 1.0], math.inf),
    ],
    ids=['one-run', 'equal', 'odd', 'even', 'zero-median'],
)
def test_spread_is_the_range_over_the_median(values: list[float], expected: float) -> None:
    """Spread is a fraction of the median, zero for one run, infinite about zero."""
    assert results.spread(values) == pytest.approx(expected)


@pytest.mark.parametrize(
    ('count', 'expected'),
    [(1, 1.0), (5, 5.0), (19, 19.0), (20, 19.0), (100, 95.0)],
)
def test_p95_is_the_nearest_rank(count: int, expected: float) -> None:
    """The 95th percentile is a member of the values, the maximum below twenty."""
    assert results.p95([float(value) for value in range(count, 0, -1)]) == expected


@pytest.mark.parametrize(
    ('metric', 'expected'),
    [('web.warm.concurrency.shared.throughput_per_s', True), ('import.wall_s', False)],
)
def test_the_metric_name_says_which_way_is_better(metric: str, expected: bool) -> None:
    """Only a rate improves upward."""
    assert results.higher_is_better(metric) is expected


def test_runs_are_appended_and_numbered_per_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each kind counts its own runs, across separate appends to one file."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-03', 'PR-00', 'before', 'fixture', 'mysql', 'a')
    results.append_runs(label, {'git_sha': 'abc'}, [_run('import'), _run('web')])
    path = results.append_runs(label, {'git_sha': 'abc'}, [_run('import')])
    content = json.loads(path.read_text())
    assert [(run['kind'], run['index']) for run in content['runs']] == [
        ('import', 1),
        ('web', 1),
        ('import', 2),
    ]


def test_a_pinned_environment_entry_cannot_change_within_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs from another commit are refused rather than mixed into the label's file."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-03', 'PR-00', 'after', 'fixture', 'mysql', 'a')
    results.append_runs(label, {'git_sha': 'abc'}, [_run()])
    with pytest.raises(ResultError, match="git_sha was 'abc' and is now 'def'"):
        results.append_runs(label, {'git_sha': 'def'}, [_run()])


def test_runs_with_other_import_keys_are_refused_within_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file's runs share one set of ``--import-key`` values."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-03', 'PR-00', 'after', 'test', 'mysql', 'a')
    results.append_runs(label, {'import_keys': {'index_workers': 22}}, [_run()])
    results.append_runs(label, {'import_keys': {'index_workers': 22}}, [_run()])
    with pytest.raises(ResultError, match='import_keys was'):
        results.append_runs(label, {'import_keys': {}}, [_run()])


def test_a_file_whose_runs_record_no_import_keys_holds_runs_that_set_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file whose runs record no ``import_keys`` takes only runs that set none."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-03', 'PR-00', 'after', 'test', 'mysql', 'a')
    results.append_runs(label, {'git_sha': 'abc'}, [_run()])
    results.append_runs(label, {'git_sha': 'abc', 'import_keys': {}}, [_run()])
    other = Label('2026-11-03', 'PR-00', 'after', 'test', 'mysql', 'b')
    results.append_runs(other, {'git_sha': 'abc'}, [_run()])
    with pytest.raises(ResultError, match=re.escape('import_keys was {} and is now')):
        results.append_runs(
            other, {'git_sha': 'abc', 'import_keys': {'index_workers': 2}}, [_run()]
        )


def test_runs_with_no_environment_recorded_take_only_runs_that_set_no_import_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default applies because the file holds runs, not because it records anything."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-03', 'PR-00', 'after', 'test', 'mysql', 'a')
    results.append_runs(label, {}, [_run()])
    with pytest.raises(ResultError, match=re.escape('import_keys was {} and is now')):
        results.append_runs(label, {'import_keys': {'index_workers': 2}}, [_run()])


@pytest.mark.parametrize(
    ('first', 'then'),
    [(4, None), (None, 4), (4, 6)],
    ids=['coordinator-then-one-process', 'one-process-then-coordinator', 'other-count'],
)
@pytest.mark.parametrize('key', ['coordinator_importers', 'importers'])
def test_runs_shared_among_importers_another_way_are_refused_within_a_file(
    key: str, first: int | None, then: int | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file's import runs share one importer count, or none (one process)."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-11', 'PR-16a', 'after', 'test', 'mysql', 'a')
    results.append_runs(label, {key: first}, [_run('import')])
    results.append_runs(label, {key: first}, [_run('import')])
    with pytest.raises(ResultError, match=f'{key} was {first!r} and is now {then!r}'):
        results.append_runs(label, {key: then}, [_run('import')])


def test_a_file_whose_runs_record_no_importer_count_takes_only_one_process_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs that record no count imported in one process; a command recording none, such
    as a web run, still appends."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-11', 'PR-16a', 'after', 'test', 'mysql', 'a')
    results.append_runs(label, {}, [_run('import')])
    results.append_runs(label, {'coordinator_importers': None}, [_run('import')])
    results.append_runs(label, {}, [_run()])
    with pytest.raises(ResultError, match='coordinator_importers was None and is now 4'):
        results.append_runs(label, {'coordinator_importers': 4}, [_run('import')])


def test_web_runs_that_warmed_or_promoted_another_way_are_refused_within_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file's web runs share their warmed states and their promotion; its import runs,
    which record neither, do not stand for a plain web run."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-11', 'PR-18', 'after', 'test', 'mysql', 'a')
    results.append_runs(label, {}, [_run('import')])
    warmed = {'warm_states': ['db-cold'], 'promotion_carts': 10000}
    results.append_runs(label, warmed, [_run()])
    results.append_runs(label, warmed, [_run()])
    with pytest.raises(ResultError, match=re.escape("warm_states was ['db-cold'] and is now []")):
        results.append_runs(label, {**warmed, 'warm_states': []}, [_run()])
    with pytest.raises(ResultError, match='promotion_carts was 10000 and is now None'):
        results.append_runs(label, {**warmed, 'promotion_carts': None}, [_run()])


#: The web measurement identity of a MySQL web run outside its scope, and of one in it.
_UNSCOPED = {'server_scope_memory_max_bytes': None, 'served_schema': None, 'copy': None}
_SCOPED = {'server_scope_memory_max_bytes': 24 << 30, 'served_schema': 'bench_s', 'copy': None}


@pytest.mark.parametrize(('first', 'then'), [(_UNSCOPED, _SCOPED), (_SCOPED, _UNSCOPED)])
def test_scoped_and_unscoped_web_runs_are_refused_within_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: dict[str, Any], then: dict[str, Any]
) -> None:
    """Either way round, the file's environment would describe only the later runs."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-12-18', 'PR-PG', 'before', 'test', 'mysql', 'a')
    results.append_runs(label, {'web_measurement': first}, [_run()])
    with pytest.raises(ResultError, match=r'web_measurement was .* and is now'):
        results.append_runs(label, {'web_measurement': then}, [_run()])


def test_web_runs_on_another_copy_are_refused_within_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy loaded again is another copy, whatever its schema is called."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-12-18', 'PR-PG', 'before', 'test', 'postgresql', 'a')
    copy = {'database': 'opus', 'schema': 'bench_s', 'dump': 'd', 'finished': '20:00'}
    served = {**_SCOPED, 'copy': copy}
    results.append_runs(label, {'web_measurement': served}, [_run()])
    reloaded = {**served, 'copy': {**copy, 'finished': '21:00'}}
    with pytest.raises(ResultError, match='web_measurement was'):
        results.append_runs(label, {'web_measurement': reloaded}, [_run()])


def test_import_runs_share_a_file_with_web_runs_of_any_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An import records no web measurement, before or after the web runs."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-12-18', 'PR-PG', 'before', 'test', 'mysql', 'a')
    results.append_runs(label, {'git_sha': 'abc'}, [_run('import')])
    results.append_runs(label, {'git_sha': 'abc', 'web_measurement': _SCOPED}, [_run()])
    path = results.append_runs(label, {'git_sha': 'abc'}, [_run('import')])
    assert json.loads(path.read_text())['environment']['web_measurement'] == _SCOPED


def test_a_web_measurement_is_refused_beside_web_runs_that_recorded_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The earlier web runs' schema, scope and copy are unknown, so they are not these."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-12-18', 'PR-PG', 'before', 'test', 'mysql', 'a')
    results.append_runs(label, {'git_sha': 'abc'}, [_run('import'), _run()])
    with pytest.raises(ResultError, match='web_measurement was None and is now'):
        results.append_runs(label, {'git_sha': 'abc', 'web_measurement': _SCOPED}, [_run()])


@pytest.mark.parametrize('earlier', sorted(results.IMPORT_COMMAND_KINDS))
def test_an_import_measurement_is_refused_beside_any_import_commands_runs_that_recorded_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, earlier: str
) -> None:
    """A scoped finalize-only run is not added to a file whose warm-up, unfinalized or
    other import command's runs recorded no scope."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-12-18', 'PR-PG', 'before', 'test', 'mysql', 'a')
    results.append_runs(label, {'git_sha': 'abc'}, [_run(earlier)])
    scoped = {'server_scope_memory_max_bytes': 24 << 30}
    with pytest.raises(ResultError, match='import_measurement was None and is now'):
        results.append_runs(
            label, {'git_sha': 'abc', 'import_measurement': scoped}, [_run('finalize')]
        )


def test_an_import_measurement_is_accepted_beside_web_runs_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Web runs record no import measurement, so the first import beside them adds one."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-12-18', 'PR-PG', 'before', 'test', 'mysql', 'a')
    results.append_runs(label, {'git_sha': 'abc'}, [_run()])
    scoped = {'server_scope_memory_max_bytes': 24 << 30}
    path = results.append_runs(label, {'import_measurement': scoped}, [_run('import')])
    assert json.loads(path.read_text())['environment']['import_measurement'] == scoped


def _recorded_kinds(tree: ast.AST) -> set[str]:
    """Return every run kind a module's code names: in a ``new_run`` call, assigned to a
    run's ``kind`` or to a variable ``kind``."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, 'id', None) == 'new_run':
            named = node.args
        elif isinstance(node, ast.Assign) and any(
            (isinstance(target, ast.Name) and target.id == 'kind')
            or (
                isinstance(target, ast.Subscript)
                and isinstance(target.slice, ast.Constant)
                and target.slice.value == 'kind'
            )
            for target in node.targets
        ):
            named = [node.value]
        else:
            continue
        found |= {
            item.value
            for value in named
            for item in ast.walk(value)
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        }
    return found


def test_every_kind_the_import_command_records_pins_its_measurement() -> None:
    """The kinds are read from ``bench_import``'s code, so a new one cannot be left out."""
    source = Path(results.__file__).with_name('bench_import.py').read_text(encoding='utf-8')
    assert _recorded_kinds(ast.parse(source)) == results.IMPORT_COMMAND_KINDS
    assert results.PINNED_BY_RUN_KIND['import_measurement'] == results.IMPORT_COMMAND_KINDS


def test_web_runs_that_planted_another_number_of_rows_are_refused_within_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same request plants fewer rows against a schema with fewer observations, so
    the rows planted are pinned beside the rows asked for."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-11', 'PR-18', 'after', 'test', 'mysql', 'a')
    asked = {'warm_states': [], 'promotion_carts': 10000}
    results.append_runs(label, {**asked, 'promotion_cart_rows': 10000}, [_run()])
    with pytest.raises(ResultError, match='promotion_cart_rows was 10000 and is now 9000'):
        results.append_runs(label, {**asked, 'promotion_cart_rows': 9000}, [_run()])


@pytest.mark.parametrize(
    ('content', 'message'),
    [
        ([], 'holds one JSON object'),
        ({'format': 2, 'environment': {}, 'runs': []}, 'format is 2'),
        ({'format': 1, 'environment': [], 'runs': []}, '"environment" must be an object'),
        ({'format': 1, 'environment': {}, 'runs': {}}, '"runs" must be a list'),
        (
            {'format': 1, 'environment': {}, 'runs': [{'kind': 'web', 'index': 1}]},
            "run 0 has no 'metrics'",
        ),
        (
            {
                'format': 1,
                'environment': {},
                'runs': [
                    {
                        'kind': 'web',
                        'index': 1,
                        'metrics': {'x': 'fast'},
                        'samples': {},
                        'details': {},
                    }
                ],
            },
            'every metric must be a finite number',
        ),
        (
            {'format': 1, 'environment': {}, 'runs': [{**_run(), 'metrics': {'x': math.nan}}]},
            'every metric must be a finite number',
        ),
        (
            {'format': 1, 'environment': {}, 'runs': [{**_run(), 'metrics': [1.0]}]},
            '"metrics" and "samples" must be objects',
        ),
        (
            {'format': 1, 'environment': {}, 'runs': [{**_run(), 'samples': {'a': ['x']}}]},
            "sample 'a' must be a list of finite numbers",
        ),
    ],
    ids=[
        'not-object',
        'format',
        'environment',
        'runs',
        'run-key',
        'metric-type',
        'metric-nan',
        'metrics-container',
        'sample-type',
    ],
)
def test_a_malformed_result_is_refused(content: object, message: str) -> None:
    """The schema is checked on every read and write, naming what is wrong."""
    with pytest.raises(ResultError, match=message):
        results.validate_result(content, 'x.json')


def test_filesystem_type_finds_the_longest_mount(tmp_path: Path) -> None:
    """The type reported is the innermost mount's, never the root's by default."""
    assert results.filesystem_type(tmp_path) != 'unknown'


def test_a_result_names_no_machines_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checkout paths become relative and home paths start with ``~``, wherever they sit."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-03', 'PR-00', 'before', 'test', 'mysql', 'a')
    run = _run('import')
    run['details']['arguments'] = [
        '--timing-json',
        str(results.REPO_ROOT / 'benchmarks' / 't.json'),
    ]
    run['details']['holdings'] = {'pds3': str(Path.home() / 'data' / 'holdings')}
    path = results.append_runs(label, {'schema': 'bench_x'}, [run])
    details = json.loads(path.read_text())['runs'][0]['details']
    assert details['arguments'] == ['--timing-json', 'benchmarks/t.json']
    assert details['holdings'] == {'pds3': '~/data/holdings'}


@pytest.mark.parametrize(
    ('values', 'kept'),
    [
        ([384.0, 425.2, 385.9], [384.0, 385.9]),
        ([0.19, 0.87, 0.22, 0.19, 0.18], [0.19, 0.22, 0.19, 0.18]),
        ([100.0, 101.0, 103.0], [100.0, 101.0, 103.0]),
        ([10.0, 10.0, 10.0, 12.0, 10.0], [10.0, 10.0, 10.0, 12.0, 10.0]),
        ([1.0, 9.0], [1.0, 9.0]),
        ([1.0, 2.0, 2.0, 100.0], [1.0, 2.0, 2.0]),
    ],
    ids=['slow-import', 'slow-request', 'ordinary', 'mostly-equal', 'two-runs', 'half-equal'],
)
def test_an_outlying_run_is_left_out(values: list[float], kept: list[float]) -> None:
    """Only a run far beyond the others' scatter goes; two runs, or a tie, keep all."""
    assert results.without_outliers(values) == kept


def test_a_run_spread_leaves_the_outlier_out_but_keeps_the_median() -> None:
    """The range is over the kept runs; the median it divides by is over every run."""
    assert results.run_spread([384.0, 425.2, 385.9]) == pytest.approx(1.9 / 385.9)
    assert results.run_spread([1.0, 2.0, 3.0]) == pytest.approx(1.0)
    assert results.run_spread([1.0, 2.0, 3.0], center=4.0) == pytest.approx(0.5)


def test_the_results_root_is_read_from_server_toml_and_expanded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / 'server.toml'
    config.write_text('[results]\nroot = "$BENCH_TEST_ROOT/results"\n', encoding='utf-8')
    monkeypatch.setenv('BENCH_TEST_ROOT', str(tmp_path))
    assert results.results_root(config) == (tmp_path / 'results').resolve()
    monkeypatch.delenv('BENCH_TEST_ROOT')
    with pytest.raises(ResultError, match='not set'):
        results.results_root(config)


@pytest.mark.parametrize(
    ('content', 'message'),
    [
        (None, 'cannot read the results directory'),
        ('[results\n', 'cannot read the results directory'),
        ('[server]\n', 'has no \\[results\\] root'),
    ],
    ids=['missing', 'invalid', 'no-root'],
)
def test_an_unusable_server_toml_is_a_result_error(
    tmp_path: Path, content: str | None, message: str
) -> None:
    """A missing, malformed or incomplete file says what is wrong with it."""
    config = tmp_path / 'server.toml'
    if content is not None:
        config.write_text(content, encoding='utf-8')
    with pytest.raises(ResultError, match=message):
        results.results_root(config)


def test_the_results_directory_is_outside_the_repository() -> None:
    assert not results.RESULTS_DIR.is_relative_to(results.REPO_ROOT)


@pytest.mark.parametrize(
    ('first', 'then', 'message'),
    [
        ({'generation_schema': None}, {'generation_schema': 'served'}, 'None and is now'),
        ({'generation_schema': 'served'}, {'generation_schema': None}, "'served' and is now"),
        ({'generation_schema': 'served'}, {'generation_schema': 'other'}, "'served' and is now"),
        ({}, {'generation_schema': 'served'}, 'None and is now'),
    ],
    ids=['full-then-update', 'update-then-full', 'other-schema', 'unrecorded-then-update'],
)
def test_an_incremental_update_is_refused_beside_other_import_runs(
    first: dict[str, object],
    then: dict[str, object],
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file holds the updates of one schema, or runs that updated none."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-14', 'PR-23', 'after', 'test', 'mysql', 'g')
    results.append_runs(label, first, [_run('import')])
    with pytest.raises(ResultError, match=f'generation_schema was {message}'):
        results.append_runs(label, then, [_run('generation_update')])


def test_updates_of_other_bundles_are_refused_within_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A switch, which records no bundles, appends beside the updates it switched in."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-14', 'PR-23', 'after', 'test', 'mysql', 'g')
    update = {'generation_schema': 'served', 'generation_update': {'bundles': 'A', 'drop': None}}
    results.append_runs(label, update, [_run('generation_update')])
    results.append_runs(label, {'generation_schema': 'served'}, [_run('generation_switch')])
    other = {**update, 'generation_update': {'bundles': 'A', 'drop': 'B'}}
    with pytest.raises(ResultError, match='generation_update was'):
        results.append_runs(label, other, [_run('generation_update')])


def test_web_runs_that_reset_to_other_states_are_refused_within_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs of the app-cold pass alone are not mixed with runs of both passes."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-14', 'PR-23', 'after', 'test', 'mysql', 'w')
    results.append_runs(label, {'cold_states': ['db-cold', 'app-cold']}, [_run()])
    with pytest.raises(ResultError, match='cold_states was'):
        results.append_runs(label, {'cold_states': ['app-cold']}, [_run()])


def test_a_label_is_checked_before_the_runs_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check refuses what the append would, and changes nothing; no file takes all."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-11-14', 'PR-23', 'after', 'test', 'mysql', 'g')
    update = {'generation_schema': 'served', 'generation_update': {'bundles': 'A', 'drop': None}}
    other = {**update, 'generation_update': {'bundles': 'B', 'drop': None}}
    results.require_appendable(label, other)
    results.append_runs(label, update, [_run('generation_update')])
    before = (tmp_path / label.file_name).read_text()
    results.require_appendable(label, update)
    with pytest.raises(ResultError, match='generation_update was'):
        results.require_appendable(label, other)
    assert (tmp_path / label.file_name).read_text() == before


#: The import measurement of a MySQL import outside its scope, and of one in it.
_IMPORT_UNSCOPED = {'server_scope_memory_max_bytes': None}
_IMPORT_SCOPED = {'server_scope_memory_max_bytes': 24 << 30}


@pytest.mark.parametrize(
    ('first', 'then'), [(_IMPORT_UNSCOPED, _IMPORT_SCOPED), (_IMPORT_SCOPED, _IMPORT_UNSCOPED)]
)
def test_scoped_and_unscoped_imports_are_refused_within_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: dict[str, Any], then: dict[str, Any]
) -> None:
    """A later import outside the scope cannot leave the earlier scope's limit standing."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-12-21', 'PR-PG', 'after', 'test', 'mysql', 'a')
    results.append_runs(label, {'import_measurement': first}, [_run('import')])
    with pytest.raises(ResultError, match=r'import_measurement was .* and is now'):
        results.append_runs(label, {'import_measurement': then}, [_run('import')])


def test_an_import_measurement_is_refused_beside_imports_that_recorded_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The earlier imports' scope is unknown, so it is not this one."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-12-21', 'PR-PG', 'after', 'test', 'mysql', 'a')
    results.append_runs(label, {'git_sha': 'abc'}, [_run('import')])
    with pytest.raises(ResultError, match='import_measurement was None and is now'):
        results.append_runs(
            label, {'git_sha': 'abc', 'import_measurement': _IMPORT_SCOPED}, [_run('import')]
        )


def test_web_runs_share_a_file_with_imports_of_any_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A web run records no import measurement, and leaves the imports' standing."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-12-21', 'PR-PG', 'after', 'test', 'mysql', 'a')
    results.append_runs(label, {'import_measurement': _IMPORT_UNSCOPED}, [_run('import')])
    path = results.append_runs(label, {'web_measurement': _SCOPED}, [_run()])
    assert json.loads(path.read_text())['environment']['import_measurement'] == _IMPORT_UNSCOPED


def _settings(pool: str, infile: str = 'ON') -> dict[str, Any]:
    """Return the server settings a MySQL command records, with the given buffer pool."""
    return {'server_settings': {'innodb_buffer_pool_size': pool, 'local_infile': infile}}


def test_runs_on_another_buffer_pool_size_are_refused_within_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server started in its scope has a smaller pool than one started without it."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-12-22', 'PR-PG', 'after', 'test', 'mysql', 'a')
    results.append_runs(label, _settings('16106127360'), [_run('import')])
    with pytest.raises(
        ResultError,
        match="server setting innodb_buffer_pool_size was '16106127360' and is now '19327352832'",
    ):
        results.append_runs(label, _settings('19327352832'), [_run()])


def test_other_server_settings_may_change_within_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the settings `PINNED_SERVER_SETTINGS` names hold a file to one value."""
    monkeypatch.setattr(results, 'RESULTS_DIR', tmp_path)
    label = Label('2026-12-22', 'PR-PG', 'after', 'test', 'mysql', 'a')
    results.append_runs(label, _settings('16106127360', 'OFF'), [_run('import')])
    path = results.append_runs(label, _settings('16106127360', 'ON'), [_run()])
    recorded = json.loads(path.read_text())['environment']['server_settings']
    assert recorded['local_infile'] == 'ON'


def test_results_of_two_buffer_pool_sizes_are_not_comparable() -> None:
    """A before and an after on two pool sizes measured two servers."""
    with pytest.raises(
        ResultError,
        match="differ in innodb_buffer_pool_size: '16106127360' and '19327352832'",
    ):
        results.check_comparable(
            {'environment': _settings('16106127360')}, {'environment': _settings('19327352832')}
        )


@pytest.mark.parametrize(
    'after',
    [
        _settings('16106127360', 'OFF'),
        {'server_settings': {'shared_buffers': '1GB'}},
        {},
    ],
    ids=['one-pool', 'one-records-none', 'no-settings'],
)
def test_results_on_one_buffer_pool_size_or_without_one_are_comparable(
    after: dict[str, Any],
) -> None:
    """A pool size only one of them records is no difference."""
    assert results.differing_settings(_settings('16106127360'), after) == []
