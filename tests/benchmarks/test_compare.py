"""The before/after table and the floors, from hand-built result files."""

import json
from pathlib import Path
from typing import Any

import pytest

from benchmarks import compare, results
from benchmarks.results import ResultError


def _result(
    runs: list[dict[str, float]],
    *,
    samples: list[dict[str, list[float]]] | None = None,
    environment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a result file whose web runs hold the given metrics and samples."""
    content: dict[str, Any] = {
        'format': 1,
        'environment': environment if environment is not None else {},
        'runs': [],
    }
    for position, metrics in enumerate(runs):
        content['runs'].append(
            {
                'kind': 'web',
                'index': position + 1,
                'metrics': metrics,
                'samples': samples[position] if samples is not None else {},
                'details': {},
            }
        )
    return content


def test_a_metric_is_summarized_by_its_median_and_spread() -> None:
    """Three runs give the middle value and the range over it."""
    summary = compare.summarize(_result([{'m_s': 1.0}, {'m_s': 3.0}, {'m_s': 2.0}]))['m_s']
    assert summary.center == 2.0
    assert summary.spread == 1.0


def test_profiled_runs_are_left_out_of_the_comparison() -> None:
    """A profiled import measures the profiler too, so it never enters a median."""
    content = _result([{'import.wall_s': 10.0}])
    content['runs'].append(
        {
            'kind': 'import_profile',
            'index': 1,
            'metrics': {'import.wall_s': 99.0},
            'samples': {},
            'details': {},
        }
    )
    assert compare.summarize(content)['import.wall_s'].values == (10.0,)


def test_the_concurrency_p95_is_pooled_across_runs() -> None:
    """The pooled p95 is not the median of the per-run p95s."""
    pools = [
        {'web.warm.concurrency.shared.latency_s': [1.0] * 19 + [10.0]},
        {'web.warm.concurrency.shared.latency_s': [1.0] * 20},
    ]
    runs = [
        {'web.warm.concurrency.shared.p95_s': 1.0},
        {'web.warm.concurrency.shared.p95_s': 1.0},
    ]
    summary = compare.summarize(_result(runs, samples=pools))['web.warm.concurrency.shared.p95_s']
    assert summary.center == 1.0
    assert summary.spread == 0.0
    pools[1]['web.warm.concurrency.shared.latency_s'] = [5.0] * 20
    runs[1]['web.warm.concurrency.shared.p95_s'] = 5.0
    pooled = compare.summarize(_result(runs, samples=pools))['web.warm.concurrency.shared.p95_s']
    assert pooled.center == 5.0
    assert pooled.spread == pytest.approx((5.0 - 1.0) / 5.0)


@pytest.mark.parametrize(
    ('metric', 'relative', 'floor', 'expected'),
    [
        ('web.warm.search.empty.wall_s', -0.20, 0.10, 'improved'),
        ('web.warm.search.empty.wall_s', -0.05, 0.10, 'within noise'),
        ('web.warm.search.empty.wall_s', 0.14, 0.10, 'within noise'),
        ('web.warm.search.empty.wall_s', 0.16, 0.10, 'regressed'),
        ('web.warm.concurrency.shared.throughput_per_s', 0.20, 0.10, 'improved'),
        ('web.warm.concurrency.shared.throughput_per_s', -0.20, 0.10, 'regressed'),
        ('import.wall_s', -0.5, None, 'no floor'),
        ('import.wall_s', None, 0.1, 'undefined change'),
    ],
    ids=[
        'faster',
        'faster-within-floor',
        'slower-within-margin',
        'slower-beyond-margin',
        'rate-up',
        'rate-down',
        'no-floor',
        'no-relative-change',
    ],
)
def test_a_change_is_judged_against_its_floor(
    metric: str, relative: float | None, floor: float | None, expected: str
) -> None:
    """Improvement needs more than the floor; a regression needs the margin beyond it."""
    assert compare.verdict(metric, relative, floor) == expected


@pytest.mark.parametrize(
    ('before', 'after', 'expected'),
    [(2.0, 1.0, -0.5), (0.0, 0.0, 0.0), (0.0, 1.0, None)],
    ids=['halved', 'both-zero', 'from-zero'],
)
def test_change_is_relative_to_before(before: float, after: float, expected: float | None) -> None:
    """A change from zero has no relative size."""
    assert compare.change(before, after) == expected


def test_the_table_carries_medians_change_floor_role_and_verdict() -> None:
    """A target row is judged against the floors file where it has the metric."""
    before = _result([{'a_s': 10.0}, {'a_s': 10.0}, {'a_s': 10.0}])
    after = _result([{'a_s': 5.0}, {'a_s': 5.0}, {'a_s': 5.0}])
    table = compare.render(before, after, {'a_s': {'floor': 0.1, 'floor_abs': 0.0}}, ['a_s'])
    assert (
        '| `a_s` | 10 | 5 | -50.0% | +0.0% / +0.0% | 10 / 5 | +10.0% (1) | target | improved |'
        in table
    )


def test_a_before_spread_larger_than_the_floor_replaces_it() -> None:
    """A noisy session judges against its own spread, not the recorded floor."""
    before = _result([{'a_s': 8.0}, {'a_s': 10.0}, {'a_s': 12.0}])
    after = _result([{'a_s': 7.0}, {'a_s': 7.0}, {'a_s': 7.0}])
    table = compare.render(before, after, {'a_s': {'floor': 0.1, 'floor_abs': 0.0}}, ['a_s'])
    assert '| +40.0% (4) | target | not improved |' in table


def test_a_metric_neither_target_nor_guard_is_reported_not_judged() -> None:
    """However far it moves, a reported metric gets no verdict."""
    before = _result([{'a_s': 10.0}, {'a_s': 10.0}])
    after = _result([{'a_s': 50.0}, {'a_s': 50.0}])
    assert '| reported | reported |' in compare.render(before, after, None)


@pytest.mark.parametrize(
    ('metric', 'expected'),
    [
        ('import.wall_s', 'guard'),
        ('import.largest.import_s', 'guard'),
        ('import.peak_tree_pss_kb', 'guard'),
        ('db.schema.index_bytes', 'guard'),
        ('web.app-cold.search.empty.wall_s', 'guard'),
        ('web.warm.search.surface_geometry.wall_s', 'guard'),
        ('web.app-cold.pages.empty.wall_s', 'guard'),
        ('web.app-cold.pages.empty.page_last.latency_s', 'reported'),
        ('web.warm.pages.empty.page_last.latency_s', 'guard'),
        ('web.warm.fanout.selected.wall_s', 'guard'),
        ('web.app-cold.autocomplete.bundleid.wall_s', 'guard'),
        ('web.warm.autocomplete.bundleid.wall_s', 'reported'),
        ('web.db-cold.search.empty.wall_s', 'reported'),
        ('web.app-cold.search.ring_radius.wall_s', 'reported'),
        ('web.warm.concurrency.shared.p95_s', 'guard'),
        ('web.warm.concurrency.shared.throughput_per_s', 'reported'),
        ('import.invocation.validate.wall_s', 'reported'),
    ],
)
def test_the_guards_are_the_ones_the_acceptance_rule_names(metric: str, expected: str) -> None:
    """Warm autocomplete and db-cold are reported; the named medians are guarded."""
    assert compare.role(metric, [], {}) == expected


def test_a_warm_guard_that_ran_no_statements_on_either_side_is_reported() -> None:
    """A warm scenario that executed nothing on both sides measured only a cache."""
    statements = {'web.warm.search.empty': 0.0}
    assert compare.role('web.warm.search.empty.wall_s', [], statements) == 'reported'


def test_a_target_is_judged_as_a_target_even_when_it_is_a_guard() -> None:
    """Naming a guard as the target makes improvement, not holding, the question."""
    assert compare.role('import.wall_s', ['import.wall_s'], {}) == 'target'


@pytest.mark.parametrize(
    ('metric_role', 'classification', 'expected'),
    [
        ('target', 'improved', 'improved'),
        ('target', 'within noise', 'not improved'),
        ('target', 'regressed', 'not improved'),
        ('guard', 'improved', 'held'),
        ('guard', 'within noise', 'held'),
        ('guard', 'regressed', 'regressed'),
        ('guard', 'no floor', 'no floor'),
        ('reported', 'regressed', 'reported'),
    ],
)
def test_a_role_decides_what_a_classification_means(
    metric_role: str, classification: str, expected: str
) -> None:
    """A target must improve; a guard must not regress; a reported metric is not judged."""
    assert compare.judgment(metric_role, classification) == expected


def _clone_measured(
    bundle_imports: float, base: float, head: float
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return a before and after result of a change measured on clones."""
    before = _result([])
    before['runs'] = [
        {
            'kind': 'import_unfinalized',
            'index': 1,
            'metrics': {'import.bundle_imports.wall_s': bundle_imports},
            'samples': {},
            'details': {},
        },
        {
            'kind': 'finalize',
            'index': 1,
            'metrics': {'import.finalization.wall_s': base},
            'samples': {},
            'details': {},
        },
    ]
    after = _result([])
    after['runs'] = [
        {
            'kind': 'finalize',
            'index': 1,
            'metrics': {'import.finalization.wall_s': head},
            'samples': {},
            'details': {},
        },
    ]
    return before, after


def test_a_finalization_within_ten_percent_of_the_full_import_holds() -> None:
    """90 s of imports and 10 s of finalization allow the after side 10 s more."""
    before, after = _clone_measured(90.0, 10.0, 20.0)
    ceiling = compare.finalization_ceiling(before, after)
    assert ceiling == {
        'before_finalization_s': 10.0,
        'after_finalization_s': 20.0,
        'before_full_import_s': 100.0,
        'allowance_s': pytest.approx(10.0),
        'excess_s': 10.0,
        'within': 1.0,
    }


def test_a_finalization_beyond_the_ceiling_is_reported_beyond_it() -> None:
    """One second more than the allowance is beyond the ceiling, and the table says so."""
    before, after = _clone_measured(90.0, 10.0, 21.0)
    assert '+11.000 s' in compare.render(before, after, None)
    assert 'beyond the ceiling' in compare.render(before, after, None)


def test_results_without_a_finalization_of_a_copy_have_no_ceiling() -> None:
    """The ceiling replaces the import guards only for a change measured on clones."""
    assert compare.finalization_ceiling(_result([{'a_s': 1.0}]), _result([{'a_s': 1.0}])) is None


def test_a_reported_metric_within_its_floor_is_left_out_unless_all_is_asked() -> None:
    """The table keeps targets, guards and real changes; --all keeps every row."""
    before = _result([{'a_s': 10.0, 'b_s': 10.0, 'n': 20.0}] * 2)
    after = _result([{'a_s': 10.5, 'b_s': 5.0, 'n': 21.0}] * 2)
    floors = {name: {'floor': 0.1, 'floor_abs': 0.0} for name in ('a_s', 'b_s')}
    floors['n'] = {'floor': 0.0, 'floor_abs': 0.0}
    table = compare.render(before, after, floors)
    assert '`a_s`' not in table
    assert '`b_s`' in table
    assert '`n`' in table
    assert '1 reported metrics that changed by no more than their floor are left out' in table
    full = compare.render(before, after, floors, everything=True)
    assert '`a_s`' in full
    assert 'left out' not in full


def test_a_target_within_its_floor_is_kept() -> None:
    """A target is always shown, improved or not."""
    before = _result([{'a_s': 10.0}] * 2)
    after = _result([{'a_s': 10.0}] * 2)
    table = compare.render(before, after, {'a_s': {'floor': 0.1, 'floor_abs': 0.0}}, ['a_s'])
    assert '| target | not improved |' in table


def test_a_metric_on_one_side_only_is_listed_unjudged() -> None:
    """A metric only one side measured shows a dash where the other side would be."""
    table = compare.render(_result([{'a_s': 1.0}]), _result([{'b_s': 1.0}]), None)
    assert '| `b_s` | - | 1 | - |' in table


def test_skipped_steps_are_printed_under_the_table() -> None:
    """A step one side does not have is named, so a missing number is explained."""
    before = _result([{'a_s': 1.0}], environment={'skipped_steps': ['write_schema_version']})
    table = compare.render(before, _result([{'a_s': 1.0}]), None)
    assert 'Steps the before side does not have: write_schema_version.' in table


@pytest.mark.parametrize('key', results.MATCHING_ENVIRONMENT_KEYS)
def test_results_measured_differently_are_refused(key: str) -> None:
    """Two server models, ownerships, cache backends, brands, user counts or imports' memory
    limits are not compared."""
    before = _result([{'a_s': 1.0}], environment={key: 'one'})
    after = _result([{'a_s': 1.0}], environment={key: 'two'})
    with pytest.raises(ResultError, match=f'differ in {key}'):
        compare.render(before, after, None)


def test_results_on_two_buffer_pool_sizes_are_refused() -> None:
    """A MySQL server started in its memory scope and one started without it are two servers."""
    before = _result(
        [{'a_s': 1.0}], environment={'server_settings': {'innodb_buffer_pool_size': '1'}}
    )
    after = _result(
        [{'a_s': 1.0}], environment={'server_settings': {'innodb_buffer_pool_size': '2'}}
    )
    with pytest.raises(ResultError, match='differ in innodb_buffer_pool_size'):
        compare.render(before, after, None)


def _import_environment(scope: int | None) -> dict[str, Any]:
    """Return the environment of MySQL imports at a 4 GiB budget, in its scope or not."""
    return {
        'server_settings': {'innodb_buffer_pool_size': str(2 << 30)},
        'import_measurement': {'server_scope_memory_max_bytes': scope},
    }


def test_imports_under_two_memory_limits_and_one_pool_size_are_refused() -> None:
    """At a budget whose pool is one size in the scope and out of it, the limit tells the
    two servers apart."""
    before = _result([{'a_s': 1.0}], environment=_import_environment(4 << 30))
    after = _result([{'a_s': 1.0}], environment=_import_environment(None))
    with pytest.raises(ResultError, match='differ in import_measurement'):
        compare.render(before, after, None)


@pytest.mark.parametrize('scope', [4 << 30, None])
def test_imports_under_one_memory_limit_are_compared(scope: int | None) -> None:
    """Two results whose imports were held alike are compared."""
    before = _result([{'a_s': 1.0}], environment=_import_environment(scope))
    after = _result([{'a_s': 1.0}], environment=_import_environment(scope))
    assert '| Metric |' in compare.render(before, after, None)


def test_two_agreeing_sessions_give_the_larger_spread() -> None:
    """Sessions whose medians differ less than their spreads agree."""
    first = _result([{'a_s': 9.0}, {'a_s': 10.0}, {'a_s': 11.0}])
    second = _result([{'a_s': 10.0}, {'a_s': 10.5}, {'a_s': 10.0}])
    entry = compare.floors_from_sessions([first, second])['a_s']
    assert entry['floor'] == pytest.approx(0.2)
    assert entry['agree'] is True
    assert entry['noisy'] is False


def test_disagreeing_sessions_give_the_range_of_their_medians() -> None:
    """Medians further apart than any spread set the floor, and are flagged."""
    first = _result([{'a_s': 10.0}, {'a_s': 10.0}])
    second = _result([{'a_s': 20.0}, {'a_s': 20.0}])
    entry = compare.floors_from_sessions([first, second])['a_s']
    assert entry['floor'] == pytest.approx(10.0 / 15.0)
    assert entry['agree'] is False
    assert entry['noisy'] is False


def test_three_sessions_that_still_disagree_mark_the_metric_noisy() -> None:
    """A third session does not hide the disagreement; it is recorded."""
    sessions = [_result([{'a_s': value}, {'a_s': value}]) for value in (10.0, 20.0, 30.0)]
    assert compare.floors_from_sessions(sessions)['a_s']['noisy'] is True


def test_the_floors_file_is_named_for_its_pr_scale_and_brand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The floors file is written to the results directory, named as the layout says."""
    monkeypatch.setattr(compare, 'RESULTS_DIR', tmp_path)
    paths = []
    for session, value in (('a', 1.0), ('b', 3.0)):
        path = tmp_path / f'2026-11-03_PR-00_before_fixture_mysql_{session}.json'
        environment = {'git_sha': 'a', 'git_dirty': False}
        path.write_text(json.dumps(_result([{'a_s': value}], environment=environment)))
        paths.append(path)
    output, disagreeing = compare.write_floors(paths)
    assert output == tmp_path / '2026-11-03_PR-00_floors_fixture_mysql.json'
    assert disagreeing == ['a_s']
    assert json.loads(output.read_text())['sessions'] == [path.name for path in paths]


def test_sessions_of_two_scales_are_not_one_floor(tmp_path: Path) -> None:
    """A floor is per scale; mixing scales is refused."""
    paths = []
    for scale in ('fixture', 'test'):
        path = tmp_path / f'2026-11-03_PR-00_before_{scale}_mysql_a.json'
        path.write_text(json.dumps(_result([{'a_s': 1.0}])))
        paths.append(path)
    with pytest.raises(ResultError, match='not one set of floor sessions'):
        compare.write_floors(paths)


def test_a_floor_needs_two_or_three_sessions(tmp_path: Path) -> None:
    """One session has no between-session range to measure."""
    with pytest.raises(ResultError, match='two sessions, or three'):
        compare.write_floors([tmp_path / '2026-11-03_PR-00_before_fixture_mysql_a.json'])


def test_a_metric_one_session_lacks_still_gets_a_floor() -> None:
    """Every metric the sessions produce has a floor, and the gap is recorded."""
    first = _result([{'a_s': 10.0, 'b_s': 4.0}, {'a_s': 12.0, 'b_s': 5.0}])
    second = _result([{'a_s': 11.0}, {'a_s': 11.0}])
    floors = compare.floors_from_sessions([first, second])
    assert floors['a_s']['missing_from'] == []
    entry = floors['b_s']
    assert entry['floor'] == pytest.approx(1.0 / 4.5)
    assert entry['missing_from'] == [1]
    assert entry['agree'] is False
    assert entry['noisy'] is False


def test_a_metric_with_its_executions_in_samples_is_summarized_over_them() -> None:
    """A plan time's spread is over its executions, not over its one run."""
    content = _result(
        [{'db.plan.x.time_s': 2.0}],
        samples=[{'db.plan.x.time_s': [1.0, 2.0, 3.0, 2.0, 2.0]}],
    )
    summary = compare.summarize(content)['db.plan.x.time_s']
    assert summary.values == (1.0, 2.0, 3.0, 2.0, 2.0)
    assert summary.center == 2.0
    assert summary.spread == 1.0


def test_one_outlying_run_sets_neither_a_spread_nor_a_floor() -> None:
    """A slow run among steady ones is listed as an outlier and leaves the floor alone."""
    steady = _result([{'a_s': 384.0}, {'a_s': 425.2}, {'a_s': 385.9}])
    other = _result([{'a_s': 388.7}, {'a_s': 386.7}, {'a_s': 387.6}])
    assert compare.summarize(steady)['a_s'].spread == pytest.approx(1.9 / 385.9)
    entry = compare.floors_from_sessions([steady, other])['a_s']
    assert entry['outliers'] == [1, 0]
    assert entry['floor'] == pytest.approx(2.0 / 387.6)


def test_a_small_time_is_judged_against_its_family_s_jitter() -> None:
    """A 20 ms request's few milliseconds of jitter are noise, whatever its fraction."""
    entry = {'floor': 0.05, 'floor_abs': 0.001}
    jitter = {'web': 0.010}
    assert compare.effective_floor('web.warm.x.wall_s', entry, jitter, 0.020) == 0.5
    assert compare.effective_floor('web.warm.x.wall_s', entry, jitter, 10.0) == 0.05
    assert compare.effective_floor('web.warm.x.statements', entry, jitter, 0.020) == 0.05
    assert compare.effective_floor('web.warm.x.wall_s', entry, jitter, 0.0) == 0.05


def test_a_family_s_jitter_is_the_median_absolute_floor_of_its_times() -> None:
    """Counts, rates and metrics outside the families have no say in it."""
    floors = {
        'web.a.wall_s': {'floor_abs': 0.002},
        'web.b.wall_s': {'floor_abs': 0.010},
        'web.c.wall_s': {'floor_abs': 0.030},
        'web.c.throughput_per_s': {'floor_abs': 50.0},
        'web.c.statements': {'floor_abs': 7.0},
        'db.plan.x.time_s': {'floor_abs': 0.0002},
        'other_s': {'floor_abs': 9.0},
    }
    assert compare.family_jitter(floors) == {'web': 0.010, 'db': 0.0002}


def test_the_option_probe_s_times_have_a_jitter_of_their_own() -> None:
    """Its cold times stay out of the db family's jitter, and are judged by their own."""
    floors = {
        'db.plan.x.time_s': {'floor_abs': 0.0002},
        'db.option_probe.default_rank.broad_build.cold_s': {'floor_abs': 0.5},
        'db.option_probe.facet.broad.mults_instrument.cold_s': {'floor_abs': 0.3},
    }
    jitter = compare.family_jitter(floors)
    assert jitter == {'db': 0.0002, 'db.option_probe': 0.4}
    entry = {'floor': 0.0, 'floor_abs': 0.0}
    assert compare.effective_floor('db.plan.y.time_s', entry, jitter, 0.002) == pytest.approx(0.1)
    assert compare.effective_floor(
        'db.option_probe.facet.selective.mults_instrument.cold_s', entry, jitter, 4.0
    ) == pytest.approx(0.1)


def test_sessions_whose_medians_differ_by_less_than_the_jitter_agree() -> None:
    """Tiny steady times in two sessions a few milliseconds apart are not a disagreement."""

    def session(base: float) -> dict[str, Any]:
        runs = [
            {'web.t.wall_s': base, 'web.big.wall_s': 1.0 + 0.02 * i, 'web.mid.wall_s': 0.5}
            for i in range(3)
        ]
        return _result(runs)

    floors = compare.floors_from_sessions([session(0.010), session(0.014)])
    entry = floors['web.t.wall_s']
    assert entry['floor_abs'] == pytest.approx(0.004)
    assert entry['spreads'] == [0.0, 0.0]
    assert entry['agree'] is True


def test_the_table_s_floor_counts_the_jitter() -> None:
    """A change of a few milliseconds on a small request is within noise."""
    before = _result([{'web.t.wall_s': 0.020}] * 3)
    after = _result([{'web.t.wall_s': 0.026}] * 3)
    floors = {'web.t.wall_s': {'floor': 0.0, 'floor_abs': 0.0}}
    table = compare.render(before, after, floors, ['web.t.wall_s'], {'web': 0.010})
    assert '| +50.0% (0.01) | target | not improved |' in table


def test_a_time_the_floors_file_lacks_is_judged_against_its_family_s_jitter() -> None:
    """A scenario newer than the floor sessions still scatters by the jitter."""
    before = _result([{'web.new.wall_s': 0.120}, {'web.new.wall_s': 0.121}] * 2)
    after = _result([{'web.new.wall_s': 0.112}] * 4)
    floors = {'web.other.wall_s': {'floor': 0.0, 'floor_abs': 0.0}}
    table = compare.render(before, after, floors, ['web.new.wall_s'], {'web': 0.012})
    assert '| target | not improved |' in table
    assert compare.unfloored_time_floor('web.new.wall_s', {'web': 0.012}, 0.120) == (
        pytest.approx(0.1)
    )
    assert compare.unfloored_time_floor('web.new.statements', {'web': 0.012}, 10.0) is None
    assert compare.unfloored_time_floor('web.new.wall_s', {}, 0.120) is None
    assert compare.unfloored_time_floor('web.new.wall_s', {'web': 0.012}, 0.0) is None


def test_a_run_whose_p95_is_an_outlier_is_left_out_of_the_pool() -> None:
    """One run with a slow tail would otherwise set the pooled p95 of the whole session."""
    name = 'web.warm.concurrency.shared'
    per_run = [1.0, 1.1, 0.95, 1.05, 9.0]
    pools = [{f'{name}.latency_s': [value] * 20} for value in per_run]
    runs = [{f'{name}.p95_s': value} for value in per_run]
    summary = compare.summarize(_result(runs, samples=pools))[f'{name}.p95_s']
    assert summary.center == 1.1
    assert summary.spread == pytest.approx(0.15 / 1.1)


def test_a_metric_two_of_three_sessions_hold_does_not_agree() -> None:
    """A session that lacks the metric leaves its agreement unmeasured."""
    sessions = [_result([{'a_s': 1.0}, {'a_s': 1.0}]) for _ in range(2)]
    sessions.append(_result([{'b_s': 1.0}, {'b_s': 1.0}]))
    entry = compare.floors_from_sessions(sessions)['a_s']
    assert entry['agree'] is False
    assert entry['missing_from'] == [2]


def _write_session(path: Path, value: float, environment: dict[str, Any]) -> Path:
    """Write one floor session holding one metric."""
    path.write_text(json.dumps(_result([{'a_s': value}], environment=environment)))
    return path


def test_a_floor_session_given_twice_is_refused(tmp_path: Path) -> None:
    """The same file twice would measure no between-session range at all."""
    path = _write_session(tmp_path / '2026-11-03_PR-00_before_fixture_mysql_a.json', 1.0, {})
    with pytest.raises(ResultError, match='given twice'):
        compare.write_floors([path, tmp_path / '.' / path.name])


@pytest.mark.parametrize(
    'second',
    [
        {'git_sha': 'b', 'git_dirty': False},
        {'git_sha': 'a', 'git_dirty': True},
        {'git_dirty': False},
        {'git_sha': 'a'},
    ],
    ids=['another-commit', 'dirty-checkout', 'no-commit', 'no-clean-status'],
)
def test_floor_sessions_of_more_than_one_clean_commit_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second: dict[str, Any]
) -> None:
    """Two commits' difference is a change, not noise."""
    monkeypatch.setattr(compare, 'RESULTS_DIR', tmp_path)
    paths = [
        _write_session(
            tmp_path / '2026-11-03_PR-00_before_fixture_mysql_a.json',
            1.0,
            {'git_sha': 'a', 'git_dirty': False},
        ),
        _write_session(tmp_path / '2026-11-03_PR-00_before_fixture_mysql_b.json', 1.0, second),
    ]
    with pytest.raises(ResultError, match='one clean commit'):
        compare.write_floors(paths)


def test_floor_sessions_that_record_no_commit_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sessions that agree only in naming no commit could be of any two commits."""
    monkeypatch.setattr(compare, 'RESULTS_DIR', tmp_path)
    paths = [
        _write_session(
            tmp_path / f'2026-11-03_PR-00_before_fixture_mysql_{session}.json',
            1.0,
            {'git_dirty': False},
        )
        for session in 'ab'
    ]
    with pytest.raises(ResultError, match='one clean commit'):
        compare.write_floors(paths)


@pytest.mark.parametrize(
    ('names', 'floors', 'message'),
    [
        (
            (
                '2026-11-03_PR-01_before_fixture_mysql_a.json',
                '2026-11-03_PR-01_after_test_mysql_a.json',
            ),
            None,
            'different scales',
        ),
        (
            (
                '2026-11-03_PR-01_after_test_mysql_a.json',
                '2026-11-03_PR-01_before_test_mysql_a.json',
            ),
            None,
            'is the before side',
        ),
        (
            (
                '2026-11-03_PR-01_before_test_mysql_a.json',
                '2026-11-03_PR-01_after_test_mysql_a.json',
            ),
            {'scale': 'fixture', 'brand': 'mysql'},
            'the floors file is of fixture mysql',
        ),
    ],
    ids=['two-scales', 'reversed', 'floors-of-another-scale'],
)
def test_a_comparison_of_files_that_do_not_belong_together_is_refused(
    names: tuple[str, str], floors: dict[str, str] | None, message: str
) -> None:
    """Mixed scales, a reversed pair, or another scale's floors would misjudge every metric."""
    with pytest.raises(ResultError, match=message):
        compare.check_labels(Path(names[0]), Path(names[1]), floors)


@pytest.mark.parametrize(
    ('value', 'expected'),
    [(None, '-'), (0.0, '0'), (12.345678, '12.35'), (0.0001234, '1.234e-04'), (2.5e6, '2.500e+06')],
    ids=['none', 'zero', 'plain', 'small', 'large'],
)
def test_a_number_is_formatted_compactly(value: float | None, expected: str) -> None:
    """Four significant digits, in exponent form at either end."""
    assert compare.format_number(value) == expected


@pytest.mark.parametrize(
    ('value', 'expected'),
    [(None, '-'), (0.095, '+9.5%'), (-0.5, '-50.0%'), (float('inf'), 'inf')],
    ids=['none', 'positive', 'negative', 'infinite'],
)
def test_a_fraction_is_formatted_as_a_signed_percentage(value: float | None, expected: str) -> None:
    """One decimal, with its sign."""
    assert compare.format_percent(value) == expected


def test_a_comparison_of_two_brands_is_refused(tmp_path: Path) -> None:
    """A MySQL file and a PostgreSQL file of one label are read back, and not compared."""
    paths = []
    for brand in ('mysql', 'postgresql'):
        path = tmp_path / f'2026-11-03_PR-01_before_test_{brand}_a.json'
        content = _result([{'a_s': 1.0}], environment={'brand': brand})
        path.write_text(json.dumps(content), encoding='utf-8')
        paths.append(str(path))
    with pytest.raises(ResultError, match="differ in brand: 'mysql' and 'postgresql'"):
        compare.main(paths)


def test_a_pooled_p95_missing_one_run_s_latencies_is_refused() -> None:
    """A run left out of the pool would be left out of the guard unseen."""
    content = _result(
        [{'web.c.p95_s': 0.2}, {'web.c.p95_s': 0.9}],
        samples=[{'web.c.latency_s': [0.1, 0.2]}, {}],
    )
    with pytest.raises(ResultError, match='lacks its latencies'):
        compare.summarize(content)


def test_a_target_neither_result_holds_is_refused() -> None:
    """A misspelt target would otherwise vanish from the table."""
    with pytest.raises(ResultError, match='target metric'):
        compare.render(_result([{'a_s': 1.0}]), _result([{'a_s': 1.0}]), None, ['a_ss'])


def test_the_import_guards_are_reported_where_the_ceiling_replaces_them() -> None:
    """A clone-measured change is held to the ceiling, not to the import guards."""
    before, after = _clone_measured(90.0, 10.0, 11.0)
    for content, value in ((before, 100.0), (after, 200.0)):
        for run in content['runs']:
            if run['kind'] == 'finalize':
                run['metrics']['import.peak_tree_pss_kb'] = value
    row = next(
        line
        for line in compare.render(before, after, None).splitlines()
        if '`import.peak_tree_pss_kb`' in line
    )
    assert row.endswith('| reported | reported |')


def _replayed(statement: str, shapes: list[str], time_s: float) -> dict[str, Any]:
    """Return a db run with one replayed read of the block ``search.x/count``."""
    return {
        'kind': 'db',
        'index': 1,
        'metrics': {'db.plan.search.x/count.time_s': time_s},
        'samples': {},
        'details': {
            'plans': [
                {
                    'tag': 'search.x/count',
                    'position': 0,
                    'kind': 'execute',
                    'statement': 'SET SESSION x = 1',
                },
                {
                    'tag': 'search.x/count',
                    'position': 1,
                    'kind': 'read',
                    'statement': statement,
                    'plan': {'shapes': shapes},
                },
            ]
        },
    }


def _db_result(*runs: dict[str, Any]) -> dict[str, Any]:
    """Return a result file holding the given runs."""
    return {'format': 1, 'environment': {}, 'runs': list(runs)}


def test_a_plan_that_changed_between_runs_is_found() -> None:
    """The same statement over another search id is matched, and its shapes counted."""
    content = _db_result(
        _replayed('SELECT 1 FROM cache_3', ['aaa'] * 5, 1.0),
        _replayed('SELECT 1 FROM cache_7', ['bbb'] * 5, 2.0),
    )
    changes = compare.plan_changes(content)
    assert [(change.tag, change.position, change.shapes) for change in changes] == [
        ('search.x/count', 1, 2)
    ]
    assert changes[0].describe() == (
        '`search.x/count` statement 1: 2 shapes (run 1: aaa x5; run 2: bbb x5)'
    )


def test_a_plan_that_changed_within_one_run_is_found() -> None:
    """Executions of one replay that took two plans are a change too."""
    content = _db_result(_replayed('SELECT 1', ['aaa', 'aaa', 'bbb', 'aaa', 'aaa'], 1.0))
    assert compare.plan_changes(content)[0].describe() == (
        '`search.x/count` statement 1: 2 shapes (run 1: aaa x4, bbb x1)'
    )


def test_a_steady_plan_or_one_without_shapes_is_not_a_change() -> None:
    """One shape throughout, or no shapes recorded, flags nothing."""
    steady = _db_result(
        _replayed('SELECT 1', ['aaa'] * 5, 1.0), _replayed('SELECT 1', ['aaa'] * 5, 1.0)
    )
    assert compare.plan_changes(steady) == []
    unshaped = _replayed('SELECT 1', [], 1.0)
    del unshaped['details']['plans'][1]['plan']['shapes']
    assert compare.plan_changes(_db_result(unshaped, _replayed('SELECT 1', ['bbb'] * 5, 1.0))) == []


def test_statements_differing_only_in_a_literal_s_form_are_matched() -> None:
    """A decimal, an integer and a negative literal at the same place are one statement."""
    content = _db_result(
        _replayed('SELECT 1 FROM t WHERE r > 70000.5', ['aaa'] * 5, 1.0),
        _replayed('SELECT 1 FROM t WHERE r > -80000', ['bbb'] * 5, 1.0),
    )
    assert [change.shapes for change in compare.plan_changes(content)] == [2]


def test_another_statement_at_the_same_place_is_not_matched() -> None:
    """Two runs that issued different statements have no plan to compare."""
    content = _db_result(
        _replayed('SELECT 1 FROM cache_3', ['aaa'] * 5, 1.0),
        _replayed('SELECT 2 FROM obs_general', ['bbb'] * 5, 1.0),
    )
    assert compare.plan_changes(content) == []


def test_a_block_whose_plan_changed_is_kept_and_marked() -> None:
    """Its rows stay in the table within their floor, and the statements are listed."""
    before = _db_result(
        _replayed('SELECT 1', ['aaa'] * 5, 1.0), _replayed('SELECT 1', ['bbb'] * 5, 1.0)
    )
    after = _db_result(
        _replayed('SELECT 1', ['aaa'] * 5, 1.0), _replayed('SELECT 1', ['aaa'] * 5, 1.0)
    )
    floors = {'db.plan.search.x/count.time_s': {'floor': 0.1, 'floor_abs': 0.0}}
    table = compare.render(before, after, floors)
    assert '| reported | reported (plan changed) |' in table
    assert 'Statements whose plan changed on the before side:' in table
    assert '- `search.x/count` statement 1: 2 shapes (run 1: aaa x5; run 2: bbb x5)' in table
    assert 'on the after side' not in table
    steady = compare.render(after, after, floors)
    assert '`db.plan.search.x/count.time_s`' not in steady
