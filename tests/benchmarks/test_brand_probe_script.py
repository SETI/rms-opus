"""What the probe does with each captured statement, and what it sends for it on each brand."""

import argparse
import contextlib
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchmarks import brand_copy, query_capture
from benchmarks.brand_copy import CopyError, VerifiedCopy
from benchmarks.brand_probe import (
    Part,
    ProbeKind,
    load_cold_start_limits,
    load_variants,
    main,
    mysql_session_setup,
    top_level_clauses,
)
from benchmarks.brand_probe import _cli as probe_cli
from benchmarks.brand_probe._catalog import ProbeBlock, probe_blocks, select_blocks, setting_name
from benchmarks.brand_probe._cli import cold_start_limit
from benchmarks.brand_probe._script import (
    DEFAULT_SCRATCH_SCHEMA,
    MYSQL_DIALECT,
    POSTGRESQL_DIALECT,
    Dialect,
    Unit,
    describe_session,
    scratch_schema_statements,
)
from benchmarks.brand_probe._session import ProbeError
from benchmarks.brand_probe._targets import MysqlTarget, PostgresTarget
from benchmarks.pg_dialect import session_settings
from tests.benchmarks.conftest import (
    BLOCK,
    BLOCKS,
    BUILD,
    CAPTURE,
    HINTED,
    PROFILE,
    PROFILE_JSON,
    SCHEMA,
    probe_script,
)

STATEMENT = {statement.position: statement for statement in BLOCK.statements}
_script = probe_script


def _units(brand: str, position: int) -> tuple[Unit, ...]:
    """Return one brand's units of one statement of the test block."""
    return probe_script(brand).units(STATEMENT[position])


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('SELECT a FROM t ORDER BY a LIMIT 3', (True, True, False)),
        ('SELECT ROW_NUMBER() OVER (ORDER BY a) FROM t', (False, False, False)),
        ('SELECT a FROM (SELECT a FROM t ORDER BY a LIMIT 1) AS s', (False, False, False)),
        ('SELECT a FROM t WHERE a = 1 FOR SHARE', (False, False, True)),
        ('SELECT a FROM t /* ORDER BY a */', (False, False, False)),
        ('SELECT a FROM t FOR UPDATE', (False, False, True)),
    ],
    ids=['order-and-limit', 'window-order', 'subquery', 'for-share', 'comment', 'for-update'],
)
def test_only_top_level_clauses_count(text: str, expected: tuple[bool, bool, bool]) -> None:
    """An ORDER BY inside a window or a subquery does not order the statement's rows."""
    clauses = top_level_clauses(text)
    assert (clauses.order_by, clauses.limit, clauses.locking) == expected


def test_every_statement_is_given_what_the_probe_does_with_it() -> None:
    """Reads, locking reads and builds run; plain writes, refusals and session state do not."""
    assert [statement.kind for statement in BLOCK.statements] == [
        ProbeKind.NOT_REPLAYED,
        ProbeKind.READ,
        ProbeKind.LOCKING_READ,
        ProbeKind.BUILD,
        ProbeKind.WRITE,
        ProbeKind.REFUSED,
        ProbeKind.READ,
        ProbeKind.NOT_REPLAYED,
        ProbeKind.NOT_REPLAYED,
    ]


def test_a_build_is_judged_by_its_select_s_clauses() -> None:
    """The ORDER BY inside ROW_NUMBER() orders the numbering, not the rows."""
    assert STATEMENT[3].clauses.order_by is False


def test_a_catalog_entry_records_the_limit_the_statement_carried() -> None:
    """The timeout reaches the result file beside the statement's clauses."""
    entry = STATEMENT[6].catalog_entry()
    assert (entry['kind'], entry['timeout_ms']) == ('read', 500)


def test_a_refusal_is_cataloged_with_its_reason() -> None:
    """Each refusal is listed individually with the translator's reason."""
    assert STATEMENT[5].catalog_entry()['reason'] == 'temporary_table'


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('SELECT 1', None),
        ('SET NAMES utf8mb4', 'names'),
        ('SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED', 'transaction'),
        ('SET @@SESSION.sql_mode = DEFAULT', 'sql_mode'),
        ('set autocommit=0', 'autocommit'),
        ('SET LOCAL innodb_lock_wait_timeout = 5', 'innodb_lock_wait_timeout'),
    ],
    ids=['not-a-set', 'names', 'transaction', 'variable', 'bare', 'local'],
)
def test_a_set_statement_names_its_setting(text: str, expected: str | None) -> None:
    """Statements setting one thing are recognized as setting it."""
    assert setting_name(text) == expected


@pytest.mark.parametrize(
    ('text', 'message'),
    [
        ('SET GLOBAL max_connections = 5', 'changes the server'),
        ('SET @@GLOBAL.max_connections = 5', 'changes the server'),
        ('SET a = 1, b = 2', 'several settings'),
        ('SET', 'names no setting'),
    ],
    ids=['global', 'global-variable', 'several', 'empty'],
)
def test_a_set_statement_the_setup_cannot_replay_is_refused(text: str, message: str) -> None:
    """A server-wide or multiple SET cannot become a connection's set-up."""
    with pytest.raises(ValueError, match=message):
        setting_name(text)


def test_the_mysql_set_up_is_the_last_value_of_each_setting() -> None:
    """The state the capture leaves a connection in, in the order its settings appear."""
    assert mysql_session_setup(CAPTURE) == (
        'SET NAMES utf8mb4',
        'set autocommit=1',
        'SET SESSION innodb_lock_wait_timeout = 50',
    )


def test_blocks_are_selected_by_tag_in_capture_order() -> None:
    """The order given does not change the capture's order."""
    chosen = select_blocks(BLOCKS, ['autocomplete.y/prefix', 'search.x/count'])
    assert [block.tag for block in chosen] == ['search.x/count', 'autocomplete.y/prefix']


def test_an_unknown_block_is_refused() -> None:
    """A misspelt tag would otherwise run nothing."""
    with pytest.raises(ValueError, match=r'has no block search\.typo'):
        select_blocks(BLOCKS, ['search.typo'])


def test_a_read_is_one_unit_timed_through_its_fetch() -> None:
    """A read sends nothing outside the clock on either brand."""
    unit = _units('postgresql', 1)[0]
    assert (unit.part, unit.before, unit.fetch, unit.after) == (Part.STATEMENT, (), True, ())


def test_mysql_keeps_the_execution_time_hint_in_the_statement() -> None:
    """MySQL limits the statement itself, so nothing is set around it."""
    unit = _units('mysql', 6)[0]
    assert (unit.before, unit.timed, unit.after) == ((), (HINTED,), ())


def test_postgresql_sets_the_same_limit_around_the_statement() -> None:
    """The limit is set before the clock and lifted after it."""
    unit = _units('postgresql', 6)[0]
    assert (unit.before, unit.timed, unit.after) == (
        ('SET statement_timeout TO 500',),
        ('SELECT "t"."id" FROM "t"',),
        ('RESET statement_timeout',),
    )


@pytest.mark.parametrize(
    ('brand', 'begin'), [('mysql', 'START TRANSACTION'), ('postgresql', 'BEGIN')]
)
def test_a_locking_read_runs_in_a_transaction_rolled_back(brand: str, begin: str) -> None:
    """No row stays locked after the measurement."""
    unit = _units(brand, 2)[0]
    assert (unit.before, unit.after, unit.recover) == ((begin,), ('ROLLBACK',), ('ROLLBACK',))


def test_a_build_is_the_insert_then_its_select_alone() -> None:
    """The build runs at the statement's place; the SELECT alone follows it."""
    assert [unit.part for unit in _units('postgresql', 3)] == [Part.BUILD, Part.SELECT]


def test_a_postgresql_build_inserts_into_an_empty_copy_of_its_target() -> None:
    """The scratch table is created and dropped outside the clock, which stops at the commit."""
    build = _units('postgresql', 3)[0]
    scratch = '"bench_probe_scratch"."search_results"'
    assert (build.before, build.timed, build.after, build.recover) == (
        (
            f'DROP TABLE IF EXISTS {scratch}',
            f'CREATE TABLE {scratch} (LIKE "bench_x"."search_results" INCLUDING ALL)',
            'BEGIN',
        ),
        (
            f'INSERT INTO {scratch} ("search_id","sort_order","obs_general_id") SELECT 7,'
            'ROW_NUMBER() OVER (ORDER BY "t"."n" ASC NULLS FIRST,"t"."id" ASC),"t"."id" FROM "t"',
            'COMMIT',
        ),
        (f'DROP TABLE IF EXISTS {scratch}',),
        ('ROLLBACK', f'DROP TABLE IF EXISTS {scratch}'),
    )


def test_a_mysql_build_inserts_the_captured_select() -> None:
    """MySQL's copy of the target is made by CREATE TABLE ... LIKE."""
    build = _units('mysql', 3)[0]
    scratch = '`bench_probe_scratch`.`search_results`'
    assert (build.before[1], build.timed[0]) == (
        f'CREATE TABLE {scratch} LIKE `bench_x`.`search_results`',
        f'INSERT INTO {scratch} (`search_id`,`sort_order`,`obs_general_id`) '
        + BUILD.split(') ', 1)[1],
    )


@pytest.mark.parametrize(
    ('brand', 'scratch'),
    [
        ('postgresql', '"bench_probe_scratch"."search_results"'),
        ('mysql', '`bench_probe_scratch`.`search_results`'),
    ],
)
def test_a_build_that_names_no_columns_inserts_without_a_list(brand: str, scratch: str) -> None:
    """An empty list is not valid SQL; the scratch table keeps the source's column order."""
    text = 'INSERT INTO `search_results` SELECT 7,1,`t`.`id` FROM `t`'
    capture = [query_capture.Block('build.z', '/api/z.json', [query_capture.Statement(1, text)])]
    (statement,) = probe_blocks(capture, PROFILE)[0].statements
    assert statement.translation.target_columns == ()
    build = probe_script(brand).units(statement)[0]
    assert build.part is Part.BUILD
    assert build.timed[0].startswith(f'INSERT INTO {scratch} SELECT 7,1,')


@pytest.mark.parametrize('position', [0, 4, 5], ids=['session-state', 'write', 'refused'])
def test_a_statement_not_executed_has_no_unit(position: int) -> None:
    """Plain writes, refusals and statements not replayed are only counted."""
    assert _units('postgresql', position) == ()


def test_postgresql_set_up_selects_the_schema_then_the_variant() -> None:
    """A variant's settings follow the translator's session settings."""
    assert _script('postgresql').setup({'random_page_cost': '1.1'}) == (
        *session_settings(SCHEMA),
        "SET random_page_cost TO '1.1'",
    )


def test_mysql_set_up_is_the_capture_s_session_state() -> None:
    """Every MySQL connection starts where the capture's connections were left."""
    assert _script('mysql').setup({}) == mysql_session_setup(CAPTURE)


def test_mysql_has_no_planner_variant() -> None:
    """A variant is PostgreSQL's alone."""
    with pytest.raises(ValueError, match='MySQL has no planner variant'):
        _script('mysql').setup({'random_page_cost': '1.1'})


def test_a_variant_setting_must_be_a_name() -> None:
    """The setting's name is written into a statement, so it must be a plain name."""
    with pytest.raises(ValueError, match='is not a setting name'):
        _script('postgresql').setup({'x; DROP TABLE t': '1'})


@pytest.mark.parametrize(
    ('brand', 'create', 'drop'),
    [
        (
            'mysql',
            ('CREATE DATABASE `s`', 'CREATE TABLE `s`.`brand_probe_scratch_mark` (id INTEGER)'),
            'DROP DATABASE IF EXISTS `s`',
        ),
        (
            'postgresql',
            ('CREATE SCHEMA "s"', 'CREATE TABLE "s"."brand_probe_scratch_mark" (id INTEGER)'),
            'DROP SCHEMA IF EXISTS "s" CASCADE',
        ),
    ],
)
def test_the_scratch_schema_is_created_marked_and_dropped(
    brand: str, create: tuple[str, str], drop: str
) -> None:
    """Builds write into a schema of the probe's own, which carries its mark."""
    dialect = MYSQL_DIALECT if brand == 'mysql' else POSTGRESQL_DIALECT
    scratch = scratch_schema_statements(dialect, 's')
    assert (scratch.create, scratch.drop) == (create, drop)


@pytest.mark.parametrize('dialect', [MYSQL_DIALECT, POSTGRESQL_DIALECT], ids=['mysql', 'pg'])
def test_the_scratch_schema_and_its_mark_are_looked_up_by_parameter(dialect: Dialect) -> None:
    """Both brands answer the two counts from ``information_schema``, the names passed apart."""
    scratch = scratch_schema_statements(dialect, 's')
    assert (scratch.exists, scratch.marked) == (
        'SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name = %s',
        'SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = %s AND table_name = %s',
    )


def test_the_description_says_how_the_scratch_schema_is_checked() -> None:
    """A schema of the name that the probe did not make is refused, which ``show`` says."""
    text = describe_session(_script('mysql'), [BLOCK], {})
    assert text.splitlines()[0] == (
        '-- once, untimed: refused if bench_probe_scratch exists without '
        'brand_probe_scratch_mark; dropped first if it has it'
    )


def test_the_description_marks_only_the_fetching_statement() -> None:
    """A build's insert and commit are timed, and neither fetches."""
    lines = _script('postgresql').describe(BLOCK, {}).splitlines()
    assert [line for line in lines if line.endswith('-- timed')] == [
        line for line in lines if line.startswith(('INSERT', 'COMMIT'))
    ]


@pytest.mark.parametrize(
    ('brand', 'expected'),
    [
        ('mysql', ['DROP TABLE IF EXISTS `bench_probe_scratch`.`search_results`']),
        (
            'postgresql',
            [
                'RESET statement_timeout',
                'DROP TABLE IF EXISTS "bench_probe_scratch"."search_results"',
            ],
        ),
    ],
)
def test_a_kept_connection_is_cleaned_up_after_each_execution(
    brand: str, expected: list[str]
) -> None:
    """The limit lifted where the brand sets one, and each build's scratch table dropped."""
    assert list(_script(brand).clean_up(BLOCK)) == expected


def test_the_description_ends_with_the_clean_up() -> None:
    """What a kept connection is sent after each execution is shown, marked."""
    lines = _script('postgresql').describe(BLOCK, {}).splitlines()
    assert lines[-2:] == [
        'RESET statement_timeout;  -- clean-up',
        'DROP TABLE IF EXISTS "bench_probe_scratch"."search_results";  -- clean-up',
    ]


def test_the_description_names_what_is_not_executed() -> None:
    """A refusal appears with its reason, where it stands in the block."""
    lines = _script('postgresql').describe(BLOCK, {}).splitlines()
    assert '-- search.x/count#5 refused: temporary_table' in lines


def test_the_repository_s_variants_are_read() -> None:
    """The variant list is data: the planner variants of the scenarios directory."""
    variants = load_variants()
    assert [(v.name, v.brand, dict(v.settings), v.passes) for v in variants] == [
        ('random_page_cost_1_1', 'postgresql', {'random_page_cost': '1.1'}, ('warm',)),
        (
            'parallel_query_off',
            'postgresql',
            {'max_parallel_workers_per_gather': '0'},
            ('warm',),
        ),
    ]


def test_the_repository_s_cold_start_limits_name_each_brand_s_figure() -> None:
    """Each brand's cold start is checked by the figure its target reports."""
    limits = load_cold_start_limits()
    assert {brand: sorted(figures) for brand, figures in limits.items()} == {
        'mysql': [MysqlTarget.COLD_FIGURE],
        'postgresql': [PostgresTarget.COLD_FIGURE],
    }


@pytest.mark.parametrize(
    ('text', 'message'),
    [
        ('[cold_start.oracle]\npages = 1\n', 'is not a table of a brand'),
        ('[cold_start.mysql]\npages = -1\n', 'cold_start.mysql.pages is -1'),
        ('[cold_start.mysql]\npages = 1.5\n', 'cold_start.mysql.pages is 1.5'),
        ('[cold_start.mysql]\npages = true\n', 'cold_start.mysql.pages is True'),
        ('cold_start = 1\n', 'cold_start must be a table'),
        ('cold_start = {mysql = 1}\n', '[cold_start.mysql] is not a table of a brand'),
    ],
    ids=['brand', 'negative', 'fraction', 'boolean', 'not-a-table', 'brand-not-a-table'],
)
def test_a_malformed_cold_start_limit_is_refused(tmp_path: Path, text: str, message: str) -> None:
    """A limit no start could be checked against is refused before anything runs."""
    path = tmp_path / 'probe.toml'
    path.write_text(text, encoding='utf-8')
    with pytest.raises(ValueError, match=re.escape(message)):
        load_cold_start_limits(path)


def test_a_brand_without_a_limit_runs_no_cold_pass() -> None:
    """A cold pass that cannot be checked is refused, naming the setting it lacks."""
    with pytest.raises(ValueError, match=re.escape('sets no cold_start.mysql.pages')):
        cold_start_limit({'postgresql': {'pages': 1}}, 'mysql', 'pages')


@pytest.mark.parametrize(
    ('text', 'message'),
    [
        ('[[variants]]\nbrand = "postgresql"\npasses = ["warm"]\nsettings = {a = "1"}\n', 'a name'),
        (
            '[[variants]]\nname = "baseline"\nbrand = "postgresql"\npasses = ["warm"]\n'
            'settings = {a = "1"}\n',
            'a name',
        ),
        (
            '[[variants]]\nname = "v"\nbrand = "oracle"\npasses = ["warm"]\nsettings = {a = "1"}\n',
            'brand',
        ),
        (
            '[[variants]]\nname = "v"\nbrand = "postgresql"\npasses = ["hot"]\nsettings = {a = "1"}\n',
            'passes',
        ),
        ('[[variants]]\nname = "v"\nbrand = "postgresql"\npasses = ["warm"]\n', 'no settings'),
        (
            '[[variants]]\nname = "v"\nbrand = "postgresql"\npasses = ["warm"]\n'
            'settings = {statement_timeout = "0"}\n',
            'sets statement_timeout, which the probe sets and lifts',
        ),
        ('variants = 1\n', 'variants must be an array of tables'),
        ('variants = [1]\n', 'variants must be an array of tables'),
    ],
    ids=[
        'unnamed',
        'named-baseline',
        'brand',
        'pass',
        'no-settings',
        'timeout',
        'not-an-array',
        'not-tables',
    ],
)
def test_a_malformed_variant_is_refused(tmp_path: Path, text: str, message: str) -> None:
    """A variant the session could not run is refused before anything runs."""
    path = tmp_path / 'variants.toml'
    path.write_text(text, encoding='utf-8')
    with pytest.raises(ValueError, match=message):
        load_variants(path)


@pytest.fixture
def capture_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Write the test capture and a profile, and verify a copy with it, as ``show`` reads them.

    The profile lies outside the copy's directory, as one named by ``brand_copy --profile``
    does, so only the path the verification records can find it.
    """
    capture = tmp_path / 'queries.sql'
    query_capture.write_capture(capture, CAPTURE)
    copy = tmp_path / 'copy'
    copy.mkdir()
    profile = tmp_path / 'elsewhere.json'
    profile.write_text(json.dumps(PROFILE_JSON), encoding='utf-8')
    digest = hashlib.sha256(profile.read_bytes()).hexdigest()

    def read_verified_copy(directory: Path, database: str) -> VerifiedCopy:
        if directory != copy:
            raise CopyError(f'{directory} holds no verification of database {database}')
        return VerifiedCopy(
            directory,
            SCHEMA,
            f'{SCHEMA}_reload',
            database,
            'C',
            profile,
            digest,
            {'reload': {'dump': 'd'}, 'postgresql': {'dump': 'd'}},
            Path('/pg/data'),
        )

    monkeypatch.setattr(brand_copy, 'read_verified_copy', read_verified_copy)
    return capture, copy


def test_a_profile_changed_since_its_verification_is_refused(
    capture_files: tuple[Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The bytes read must be the ones verified, even when the file changes after the check."""
    (tmp_path / 'elsewhere.json').write_text(json.dumps(PROFILE_JSON) + '\n', encoding='utf-8')
    status = main(_show(capture_files, '--brand', 'mysql'))
    assert status == 1
    assert 'changed after the copy was verified' in capsys.readouterr().err


def _show(files: tuple[Path, Path], *extra: str) -> list[str]:
    """Return the ``show`` command line for the test capture."""
    return ['show', '--capture', str(files[0]), '--copy', str(files[1]), *extra]


@pytest.mark.parametrize(
    ('mysql_copy', 'schema'),
    [((), f'{SCHEMA}_reload'), (('--mysql-copy', 'source'), SCHEMA)],
    ids=['reload', 'source'],
)
def test_mysql_is_timed_on_the_reload_unless_the_source_is_asked_for(
    capture_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    mysql_copy: tuple[str, ...],
    schema: str,
) -> None:
    """The reload went through the same bulk load as PostgreSQL's copy; the source is the control."""
    assert main(_show(capture_files, '--brand', 'mysql', *mysql_copy)) == 0
    assert f'LIKE `{schema}`.`search_results`' in capsys.readouterr().out


def test_an_unverified_copy_is_refused(
    capture_files: tuple[Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Nothing is timed on a copy whose verification is not clean."""
    status = main(_show((capture_files[0], tmp_path), '--brand', 'mysql'))
    assert status == 1
    assert 'holds no verification of database opus_probe' in capsys.readouterr().err


def test_show_prints_what_a_session_sends(
    capture_files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Show prints the statements of the variant asked for, connecting to nothing."""
    status = main(
        _show(capture_files, '--brand', 'postgresql', '--variant', 'random_page_cost_1_1')
    )
    out = capsys.readouterr().out
    assert status == 0
    assert "SET random_page_cost TO '1.1';  -- setup" in out.splitlines()


def test_show_refuses_an_unknown_block(
    capture_files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """The refusal is a message and a failing status, not a traceback."""
    status = main(_show(capture_files, '--brand', 'mysql', '--block', 'search.typo'))
    assert status == 1
    assert 'the capture has no block search.typo' in capsys.readouterr().err


def test_show_refuses_a_variant_of_the_other_brand(
    capture_files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """MySQL has no planner variant to show."""
    status = main(_show(capture_files, '--brand', 'mysql', '--variant', 'random_page_cost_1_1'))
    assert status == 1
    assert 'no mysql variant is named random_page_cost_1_1' in capsys.readouterr().err


def test_a_block_s_family_is_its_scenario() -> None:
    """Blocks are totaled by the scenario they came from."""
    assert [block.family for block in BLOCKS] == ['search', 'autocomplete']


def test_a_block_s_executed_statements_are_its_reads_and_builds() -> None:
    """Only what runs is executed."""
    block: ProbeBlock = BLOCK
    assert [statement.position for statement in block.executed] == [1, 2, 3, 6]


def test_a_profile_of_another_schema_is_refused(
    capture_files: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The probe reads the schema the copy holds, never one a profile names."""
    profile = tmp_path / 'other.json'
    profile.write_text(json.dumps({**PROFILE_JSON, 'schema': 'bench_other'}), encoding='utf-8')
    digest = hashlib.sha256(profile.read_bytes()).hexdigest()
    copy = VerifiedCopy(
        capture_files[1],
        SCHEMA,
        f'{SCHEMA}_reload',
        'opus_probe',
        'C',
        profile,
        digest,
        {},
        Path('/pg/data'),
    )
    monkeypatch.setattr(brand_copy, 'read_verified_copy', lambda _directory, _database: copy)
    assert main(_show(capture_files, '--brand', 'postgresql')) == 1
    assert f'profiles schema bench_other, not {SCHEMA}' in capsys.readouterr().err


def _live_copy(loads: dict[str, Any], data_directory: str = '/pg/data') -> VerifiedCopy:
    """Return a verified copy whose verification recorded these loads, on this server."""
    return VerifiedCopy(
        Path('/dump'),
        SCHEMA,
        f'{SCHEMA}_reload',
        'opus_probe',
        'C',
        Path('/p.json'),
        'x',
        loads,
        Path(data_directory),
    )


def _postgres_target(datadir: str = '/pg/data', running: bool = True) -> PostgresTarget:
    """Return a PostgreSQL target over a stand-in server serving `datadir`."""
    server = SimpleNamespace(
        config=SimpleNamespace(datadir=Path(datadir)),
        is_running=lambda: running,
        connect=lambda _database: contextlib.nullcontext(),
    )
    return PostgresTarget(server, SimpleNamespace(), 'opus_probe')  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _no_saved_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold no web run's saved rows, unless a test says otherwise."""
    monkeypatch.setattr(probe_cli, 'pending_saved_rows', lambda _connection, _schema: None)


def _mysql_target() -> MysqlTarget:
    """Return a MySQL target over a stand-in server."""
    server = SimpleNamespace(
        is_running=lambda: True, connect=lambda: SimpleNamespace(close=lambda: None)
    )
    return MysqlTarget(server, SimpleNamespace(), SCHEMA)  # type: ignore[arg-type]


_LOAD = {'dump': 'a', 'finished': '2026-12-18T20:00:00+00:00'}


@pytest.mark.parametrize(
    ('live', 'refused'),
    [
        (_LOAD, None),
        ({**_LOAD, 'dump': 'b'}, "recorded dump 'b', not 'a'"),
        (None, 'no completion'),
    ],
    ids=['verified', 'another-dump', 'none'],
)
def test_a_postgresql_session_times_only_the_load_verified(
    monkeypatch: pytest.MonkeyPatch, live: dict[str, Any] | None, refused: str | None
) -> None:
    """A copy loaded again from another dump keeps the older verification, but not its record."""
    read: list[str] = []

    def completion(_connection: Any, schema: str) -> dict[str, Any] | None:
        read.append(schema)
        return live

    monkeypatch.setattr(brand_copy, 'read_postgres_completion', completion)
    args = argparse.Namespace(mysql_copy='reload')
    copy = _live_copy({'reload': None, 'postgresql': _LOAD})
    if refused is None:
        probe_cli._require_live_copy(args, _postgres_target(), copy)
    else:
        with pytest.raises(
            CopyError, match=f'is not the load that was verified: postgresql: .*{refused}'
        ):
            probe_cli._require_live_copy(args, _postgres_target(), copy)
    assert read == [SCHEMA]


def test_a_postgresql_session_runs_on_the_server_the_copy_was_verified_on() -> None:
    """A verification on one installation does not vouch for a copy on another."""
    copy = _live_copy({'postgresql': _LOAD}, data_directory='/pg16/data')
    with pytest.raises(CopyError, match='verified on the PostgreSQL server of /pg16/data, not'):
        probe_cli._require_live_copy(
            argparse.Namespace(mysql_copy='reload'), _postgres_target('/pg19/data'), copy
        )


@pytest.mark.parametrize(('mysql_copy', 'read'), [('reload', [f'{SCHEMA}_reload']), ('source', [])])
def test_a_mysql_session_checks_the_reload_it_reads(
    monkeypatch: pytest.MonkeyPatch, mysql_copy: str, read: list[str]
) -> None:
    """The source holds no completion record, so only the reload is checked."""
    schemas: list[str] = []

    def completion(_connection: Any, schema: str) -> dict[str, Any]:
        schemas.append(schema)
        return {**_LOAD, 'dump': 'b'}

    monkeypatch.setattr(brand_copy, 'read_mysql_completion', completion)
    copy = _live_copy({'reload': _LOAD, 'postgresql': _LOAD})
    target = _mysql_target()
    if mysql_copy == 'reload':
        with pytest.raises(CopyError, match="reload: its load recorded dump 'b'"):
            probe_cli._require_live_copy(argparse.Namespace(mysql_copy=mysql_copy), target, copy)
    else:
        probe_cli._require_live_copy(argparse.Namespace(mysql_copy=mysql_copy), target, copy)
    assert schemas == read


def test_a_stopped_server_is_refused_before_anything_is_read() -> None:
    """Nothing is connected to; the refusal names how to start the server."""
    copy = _live_copy({}, data_directory='/elsewhere')
    with pytest.raises(ProbeError, match='server is not running; start it first'):
        probe_cli._require_live_copy(
            argparse.Namespace(mysql_copy='reload'), _postgres_target(running=False), copy
        )


def test_a_copy_holding_a_web_run_s_saved_rows_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its rows are a web run's, not the load's, until they are put back; the command is named."""
    monkeypatch.setattr(brand_copy, 'read_postgres_completion', lambda _c, _s: _LOAD)
    monkeypatch.setattr(
        probe_cli, 'pending_saved_rows', lambda _connection, schema: f'{schema}_bench_web_saved'
    )
    copy = _live_copy({'reload': None, 'postgresql': _LOAD})
    with pytest.raises(CopyError) as refused:
        probe_cli._require_live_copy(
            argparse.Namespace(mysql_copy='reload'), _postgres_target(), copy
        )
    assert f'schema {SCHEMA}_bench_web_saved of database opus_probe' in str(refused.value)
    assert (
        'python -m benchmarks.bench_web --brand postgresql --database opus_probe --copy /dump'
        in str(refused.value)
    )


@pytest.mark.parametrize(
    ('text', 'message'),
    [
        ('SET SESSION sql_mode = DEFAULT', 'sets sql_mode'),
        ('SET SESSION innodb_lock_wait_timeout = @@GLOBAL.innodb_lock_wait_timeout', 'reads'),
        ('SET NAMES @charset', 'reads'),
    ],
    ids=['another-setting', 'global-value', 'user-variable'],
)
def test_a_capture_setting_what_the_setup_does_not_replay_is_refused(
    text: str, message: str
) -> None:
    """Only the settings OPUS's captures make, to values written out, set a connection up."""
    capture = [query_capture.Block('b', '/x', [query_capture.Statement(1, text)])]
    with pytest.raises(ValueError, match=message):
        mysql_session_setup(capture)


def _qualified_blocks() -> tuple[list[query_capture.Block], list[ProbeBlock]]:
    """Return a capture whose one read names the profiled schema, and its blocks."""
    capture = [
        query_capture.Block(
            'search.q/x',
            '/api/x.json',
            [query_capture.Statement(1, f'SELECT `{SCHEMA}`.`t`.`id` FROM `{SCHEMA}`.`t`')],
        )
    ]
    return capture, probe_blocks(capture, PROFILE)


def test_a_capture_naming_the_source_is_refused_on_the_reload() -> None:
    """The reload would read the source's rows for it, and time them as the reload's."""
    capture, blocks = _qualified_blocks()
    args = argparse.Namespace(
        brand='mysql', mysql_copy='reload', scratch_schema=DEFAULT_SCRATCH_SCHEMA
    )
    with pytest.raises(ValueError, match=f'search.q/x#0 name schema {SCHEMA}.*--mysql-copy source'):
        probe_cli._script(args, capture, blocks, PROFILE, _live_copy({}))


@pytest.mark.parametrize(('brand', 'mysql_copy'), [('mysql', 'source'), ('postgresql', 'reload')])
def test_a_capture_naming_the_source_runs_where_that_is_the_schema_read(
    brand: str, mysql_copy: str
) -> None:
    """On the source, and on PostgreSQL's copy of the source's name, the name is the rows'."""
    capture, blocks = _qualified_blocks()
    args = argparse.Namespace(
        brand=brand, mysql_copy=mysql_copy, scratch_schema=DEFAULT_SCRATCH_SCHEMA
    )
    assert probe_cli._script(args, capture, blocks, PROFILE, _live_copy({})).schema == SCHEMA


def _run_line(files: tuple[Path, Path], *extra: str) -> list[str]:
    """Return a ``run`` command line for the test capture."""
    return [
        'run',
        '--capture',
        str(files[0]),
        '--copy',
        str(files[1]),
        '--scale',
        'test',
        '--side',
        'before',
        '--pr',
        'PR-x',
        '--session',
        'a',
        *extra,
    ]


@pytest.fixture
def no_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make reaching a server fail the test, so a refusal must come before it."""

    def target(_args: argparse.Namespace, _schema: str) -> None:
        raise AssertionError('the session reached its server')

    monkeypatch.setattr(probe_cli, '_target', target)


@pytest.mark.usefixtures('no_server')
@pytest.mark.parametrize(
    ('extra', 'message'),
    [
        (
            ('--brand', 'postgresql', '--scratch-schema', 's' * 64),
            'longer than PostgreSQL keeps (63 bytes)',
        ),
        (
            ('--brand', 'mysql', '--repetitions', '0'),
            'a warm pass needs one repetition or more, not 0',
        ),
    ],
    ids=['long-scratch-name', 'no-warm-repetition'],
)
def test_a_session_that_would_misrecord_is_refused_before_its_server(
    capture_files: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    extra: tuple[str, ...],
    message: str,
) -> None:
    """A truncated scratch name or a warm pass of no executions is refused, not recorded."""
    assert main(_run_line(capture_files, *extra)) == 1
    assert message in capsys.readouterr().err


def test_a_block_tag_holding_a_double_underscore_is_refused(
    capture_files: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Its kept rows would be named like those of the tag with a ``/`` there."""
    statement = query_capture.Statement(1, 'SELECT `t`.`id` FROM `t`')
    query_capture.write_capture(
        capture_files[0],
        [
            query_capture.Block('search.a/b', '/x', [statement]),
            query_capture.Block('search.a__b', '/y', [statement]),
        ],
    )
    assert main(_show(capture_files, '--brand', 'mysql')) == 1
    assert 'block tags search.a__b hold __' in capsys.readouterr().err
