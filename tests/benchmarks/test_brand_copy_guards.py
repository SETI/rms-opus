"""What the copy's commands refuse, and what they hold, before they change a copy or a dump.

Each server is a stand-in that records what it is sent, so that the order of a command's
checks, locks and changes can be seen without a server.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import runpy
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
import pytest

from benchmarks.brand_copy import CopyError, _cli, _definition, _dump, _mysql_load, _profile
from benchmarks.brand_copy._definition import (
    UTC_SESSION,
    Key,
    KeyPart,
    SchemaDefinition,
    View,
)
from benchmarks.brand_copy._layout import DIGITS_CONVERTED, integer_text
from benchmarks.brand_copy._mysql_load import MysqlLoad, table_statement
from benchmarks.brand_copy._pg_types import C_COLLATION
from benchmarks.brand_copy._postgres import (
    DEFAULT_DATABASE,
    STANDARD_STRINGS,
    UTC_TIME_ZONE,
    PostgresLoad,
    PostgresLoadOptions,
    load_postgresql,
    resolve_collation,
)
from benchmarks.brand_copy._profile import FACTS_FILE, PROFILE_FILE
from benchmarks.brand_copy._record import write_verification
from benchmarks.results import ResultError
from tests.benchmarks.test_brand_copy_layout import _FULL, _layout
from tests.benchmarks.test_brand_copy_layout_runs import (
    _EMPTY_PROFILE,
    _INDEX_BUILD,
    _Loads,
    _Mysql,
    _MysqlConnection,
    _no_fingerprint,
    _no_rows,
    _Postgres,
    _Replacing,
    _Result,
    creatable,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_LABEL = ['--scale', 'test', '--side', 'before', '--pr', 'PR-9', '--session', 'copy']

_DEFINITION = dataclasses.replace(_FULL, index_build=_INDEX_BUILD)

#: The definition of collation ``C`` as the catalog gives it.
_C_DEFINITION = {
    'schema': 'pg_catalog',
    'name': 'C',
    'provider': 'libc',
    'locale': 'C',
    'deterministic': True,
    'version': None,
}


# What the dump refuses to record.


def _answer(rows_by_text: dict[str, list[tuple[Any, ...]]]) -> Any:
    """Return a ``query`` that answers each statement by the first text it holds."""

    def query(_connection: object, statement: str, *_: object) -> list[tuple[Any, ...]]:
        return next((rows for text, rows in rows_by_text.items() if text in statement), [])

    return query


def test_a_primary_key_with_a_descending_part_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy's primary key keeps only its columns, and would ascend on PostgreSQL."""
    rows = [
        ('PRIMARY', 0, 'a', None, 'A', 'BTREE', None),
        ('PRIMARY', 0, 'b', None, 'D', 'BTREE', None),
    ]
    monkeypatch.setattr(_definition, 'query', _answer({'STATISTICS': rows}))
    with pytest.raises(CopyError, match='t: its primary key has a descending part'):
        _definition._read_keys(None, 's', 't')


def test_an_ascending_primary_key_keeps_its_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every part ascending, the key is its columns in key order."""
    rows = [
        ('PRIMARY', 0, 'a', None, 'A', 'BTREE', None),
        ('PRIMARY', 0, 'b', None, 'A', 'BTREE', None),
    ]
    monkeypatch.setattr(_definition, 'query', _answer({'STATISTICS': rows}))
    assert _definition._read_keys(None, 's', 't') == (('a', 'b'), ())


def test_a_name_holding_a_dot_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A load's metric names join table, view and key names with dots."""
    plain = _FULL.tables[0]
    tables = {
        'a.b': dataclasses.replace(plain, name='a.b'),
        'c': dataclasses.replace(plain, name='c', keys=(Key('k.upper', False, (KeyPart('id'),)),)),
        'd': dataclasses.replace(plain, name='d', keys=(Key('k', False, (KeyPart('id'),)),)),
    }
    answers: dict[str, list[tuple[Any, ...]]] = {
        'SCHEMATA': [('utf8mb4', 'utf8mb4_0900_ai_ci')],
        'information_schema.TABLES': [(name,) for name in tables],
        'VERSION()': [('8.0.46',)],
    }
    monkeypatch.setattr(_definition, 'query', _answer(answers))
    monkeypatch.setattr(_definition, 'read_table', lambda _c, _s, name: tables[name])
    monkeypatch.setattr(
        _definition, '_read_views', lambda *_: (View('v.w', (), '', False, '', ()),)
    )
    monkeypatch.setattr(_definition, 'read_index_build', lambda _c: {})
    with pytest.raises(CopyError) as raised:
        _definition.read_definition(None, 's')
    assert str(raised.value).endswith(": 'a.b', 'v.w', key 'k.upper' of 'c'")


def test_a_dump_holding_a_name_with_a_dot_is_refused_when_it_is_read() -> None:
    """A definition file is held to the rule a schema read from MySQL is held to."""
    plain = _FULL.tables[0]
    dotted = dataclasses.replace(plain, keys=(Key('k.upper', False, (KeyPart('id'),)),))
    text = dataclasses.replace(_FULL, tables=(dotted, *_FULL.tables[1:])).to_json()
    with pytest.raises(CopyError, match=r"key 'k\.upper' of "):
        SchemaDefinition.from_json(text)


def test_a_definition_file_that_is_not_an_object_is_refused() -> None:
    """A JSON list, or text that is not JSON, is no definition."""
    with pytest.raises(CopyError, match='the definition is a JSON list, not an object'):
        SchemaDefinition.from_json('[]')
    with pytest.raises(CopyError, match='the definition is not JSON'):
        SchemaDefinition.from_json('{')


def test_a_directory_without_a_dump_is_refused(tmp_path: Path) -> None:
    """The command names the missing file rather than failing with a traceback."""
    with pytest.raises(CopyError, match=r'definition\.json does not exist: .* holds no dump'):
        SchemaDefinition.load(tmp_path)


class _DumpConnection(_MysqlConnection):
    """A connection that answers the dump's reads of a one-table schema."""

    def cursor(self, *_: object) -> Any:
        """Stand in for the streaming cursor, which streams no rows."""
        return _EmptyCursor()


class _EmptyCursor:
    """A cursor of no rows."""

    def execute(self, *_: object) -> None:
        """Run nothing."""

    def fetchmany(self, *_: object) -> list[Any]:
        """Return no rows."""
        return []

    def close(self) -> None:
        """Close."""


class _DumpServer(_Mysql):
    """A server whose connection reads as the dump needs."""

    def connect(self) -> _DumpConnection:
        """Open a connection."""
        return _DumpConnection()


def test_the_dump_is_private_to_its_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An existing empty directory is made private; every directory and file written is too."""
    table = _FULL.tables[0]
    definition = dataclasses.replace(_FULL, tables=(table,), views=())
    counts = [(0,) + (0,) * len(table.columns)]
    monkeypatch.setattr(_dump, 'query', _answer({'COUNT(*)': counts}))
    monkeypatch.setattr(_dump, 'read_definition', lambda _c, _s: definition)
    directory = tmp_path / 'dump'
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    _dump.dump_schema(_DumpServer(), 's', directory)  # type: ignore[arg-type]  # a server stand-in
    modes = {
        path.relative_to(directory).as_posix(): stat.S_IMODE(path.stat().st_mode)
        for path in (directory, *directory.rglob('*'))
    }
    assert modes == {
        '.': 0o700,
        'rows': 0o700,
        f'rows/{table.name}.tsv': 0o600,
        'definition.json': 0o600,
    }


def test_a_schema_the_dump_cannot_read_leaves_the_directory_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The definition is read before anything is written, so the same directory can be reused."""

    def absent(_connection: object, schema: str) -> SchemaDefinition:
        raise CopyError(f'schema {schema!r} does not exist')

    monkeypatch.setattr(_dump, 'query', _answer({}))
    monkeypatch.setattr(_dump, 'read_definition', absent)
    with pytest.raises(CopyError, match='does not exist'):
        _dump.dump_schema(_DumpServer(), 'typo', tmp_path / 'dump')  # type: ignore[arg-type]  # a server stand-in
    assert not (tmp_path / 'dump').exists()


# The MySQL reload.


@pytest.mark.parametrize(
    'statement',
    [
        'CREATE TABLE `other` (\n  `id` int\n)',
        'DROP DATABASE `s`',
        'CREATE TABLE IF NOT EXISTS `mult` (\n  `id` int\n)',
    ],
    ids=['other-table', 'not-create', 'other-form'],
)
def test_a_definition_that_is_not_a_create_table_of_its_table_is_refused(statement: str) -> None:
    """Only ``SHOW CREATE TABLE``'s own start, naming the table, is run."""
    table = dataclasses.replace(_FULL.tables[0], name='mult', create_statement=statement)
    with pytest.raises(CopyError, match='mult: its definition in the dump is not a CREATE TABLE'):
        table_statement(table)


def test_a_create_table_of_its_table_is_run_without_its_keys() -> None:
    """The statement is the definition with its secondary keys set apart."""
    statement = 'CREATE TABLE `m``t` (\n  `id` int,\n  PRIMARY KEY (`id`),\n  KEY `k` (`id`)\n)'
    table = dataclasses.replace(_FULL.tables[0], name='m`t', create_statement=statement)
    assert table_statement(table) == 'CREATE TABLE `m``t` (\n  `id` int,\n  PRIMARY KEY (`id`)\n)'


def _reload(
    monkeypatch: pytest.MonkeyPatch, *, exists: bool, replace: bool, definition: SchemaDefinition
) -> list[str]:
    """Run the reload on stand-ins until its time zone; return its statements and events."""
    sent: list[str] = []

    def query(_connection: object, statement: str, *_: object) -> list[Any]:
        sent.append(statement)
        if statement == UTC_SESSION:
            raise _StopError
        return []

    monkeypatch.setattr(_mysql_load, 'query', query)
    monkeypatch.setattr(_mysql_load, 'connect_local_infile', lambda _server: _MysqlConnection())
    monkeypatch.setattr(_mysql_load, 'read_index_build', lambda _connection: _INDEX_BUILD)
    monkeypatch.setattr(_mysql_load, 'schema_exists', lambda _connection, _schema: exists)
    monkeypatch.setattr(_mysql_load, 'dump_fingerprint', _no_fingerprint)
    with contextlib.suppress(_StopError, CopyError):
        _mysql_load.load_mysql(
            _Mysql(),  # type: ignore[arg-type]  # a server stand-in
            Path(),
            definition,
            replace=replace,
            before_change=lambda: sent.append('invalidated'),
        )
    return sent


class _StopError(Exception):
    """Ends a run once the statement under test has been sent."""


def test_a_reload_refused_for_an_existing_schema_keeps_the_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing changed, so the verification still holds."""
    sent = _reload(monkeypatch, exists=True, replace=False, definition=creatable(_DEFINITION))
    assert 'invalidated' not in sent


def test_a_replacing_reload_forgets_the_verification_just_before_the_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every check has passed; the verification goes before the schema does."""
    sent = _reload(monkeypatch, exists=True, replace=True, definition=creatable(_DEFINITION))
    assert sent[:2] == ['invalidated', 'DROP DATABASE `s_reload`']


def test_a_reload_of_a_foreign_definition_is_refused_before_anything_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The definitions are checked before the server is reached."""
    sent = _reload(monkeypatch, exists=True, replace=True, definition=_DEFINITION)
    assert sent == []


# The PostgreSQL load.


def _invalidating(server: _Postgres) -> Any:
    """Return a ``before_change`` that records itself among the server's statements."""
    return lambda: server.sent.append('invalidated')


@pytest.mark.parametrize('pending', [1, 0], ids=['refused', 'replaced'])
def test_a_load_forgets_the_verification_only_once_it_will_change_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pending: int
) -> None:
    """A load refused for a web run's saved rows changes nothing and keeps the verification."""
    monkeypatch.setattr('benchmarks.brand_copy._postgres._copy_rows', _no_rows)
    monkeypatch.setattr('benchmarks.brand_copy._postgres.dump_fingerprint', _no_fingerprint)
    server = _Replacing(pending)
    options = PostgresLoadOptions(database='db', layout=_layout(tmp_path), replace=True)
    with pytest.raises(CopyError):
        load_postgresql(
            server,  # type: ignore[arg-type]  # a server stand-in
            tmp_path,
            _DEFINITION,
            _EMPTY_PROFILE,
            options,
            before_change=_invalidating(server),
        )
    if pending:
        assert 'invalidated' not in server.sent
    else:
        at = server.sent.index('invalidated')
        assert server.sent[at + 1] == f'DROP SCHEMA "{_DEFINITION.schema}" CASCADE'


def test_a_view_of_another_schema_is_refused_before_the_copy_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No search path decides what it reads; the copy is left as it was."""
    monkeypatch.setattr('benchmarks.brand_copy._postgres.dump_fingerprint', _no_fingerprint)
    view = View('v', (), 'select `o`.`t`.`id` AS `id` from `o`.`t`', False, '', ())
    definition = dataclasses.replace(_DEFINITION, views=(view,))
    server = _Replacing(0)
    options = PostgresLoadOptions(database='db', layout=_layout(tmp_path), replace=True)
    with pytest.raises(CopyError, match=r'view v: .*o\.t is not a table of schema s'):
        load_postgresql(
            server,  # type: ignore[arg-type]  # a server stand-in
            tmp_path,
            definition,
            _EMPTY_PROFILE,
            options,
            before_change=_invalidating(server),
        )
    assert 'invalidated' not in server.sent
    assert not any(statement.startswith('DROP SCHEMA') for statement in server.sent)


class _CollationIn(_Replacing):
    """A server whose copy exists and whose collation ``C`` a ``COLLATE`` clause finds in a schema."""

    def __init__(self, schema: str) -> None:
        """Hold the schema the collation is found in."""
        super().__init__(pending=0)
        self.schema = schema

    def execute(self, statement: str, _parameters: list[Any] | None = None) -> _Result:
        """Answer that the collation exists, in `schema`."""
        if statement.startswith('SELECT 1 FROM pg_collation'):
            self.sent.append(statement)
            return _Result((1,))
        if 'FROM pg_collation co' in statement:
            self.sent.append(statement)
            return _Result((self.schema, 'C', 'c', 'C', True, None))
        return super().execute(statement, _parameters)


def test_a_collation_found_in_the_copy_is_refused_before_the_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drop would take the collation with it, and the load would fail with no copy left."""
    monkeypatch.setattr('benchmarks.brand_copy._postgres.dump_fingerprint', _no_fingerprint)
    server = _CollationIn(_DEFINITION.schema)
    options = PostgresLoadOptions(database='db', replace=True)
    with pytest.raises(CopyError, match="collation 'C' is found in schema s, the copy itself"):
        load_postgresql(
            server,  # type: ignore[arg-type]  # a server stand-in
            tmp_path,
            _DEFINITION,
            _EMPTY_PROFILE,
            options,
            before_change=_invalidating(server),
        )
    assert 'invalidated' not in server.sent
    assert not any(statement.startswith('DROP SCHEMA') for statement in server.sent)


class _Unresolved:
    """A connection on which a ``COLLATE`` clause finds no collation."""

    def execute(self, *_: object) -> None:
        """Fail as the server does."""
        raise psycopg.errors.UndefinedObject('collation "x" for encoding "UTF8" does not exist')


def test_a_collation_no_collate_clause_finds_is_refused() -> None:
    """One outside the search path exists, but the load's clauses would not find it."""
    with pytest.raises(CopyError, match="collation 'C' is not one a COLLATE clause finds"):
        resolve_collation(_Unresolved(), C_COLLATION, 's')  # type: ignore[arg-type]  # a connection stand-in


def test_a_collation_outside_the_copy_is_taken(tmp_path: Path) -> None:
    """``C`` resolves to ``pg_catalog``'s."""
    resolve_collation(_CollationIn('pg_catalog'), C_COLLATION, 's')  # type: ignore[arg-type]  # a connection stand-in


def test_the_load_writes_its_literals_for_standard_strings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The string mode is pinned on the load's connection right after its time zone."""
    monkeypatch.setattr('benchmarks.brand_copy._postgres.dump_fingerprint', _no_fingerprint)
    server = _Postgres(broken='mult')
    with pytest.raises(CopyError, match="no collation 'C'"):
        load_postgresql(server, tmp_path, _DEFINITION, _EMPTY_PROFILE, PostgresLoadOptions())  # type: ignore[arg-type]  # a server stand-in
    assert server.sent[1:3] == [UTC_TIME_ZONE, STANDARD_STRINGS]


# The profile.


def test_a_source_that_no_longer_holds_the_dumped_rows_is_not_profiled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each table's row count is compared with the dump's before any order is measured."""
    sent: list[str] = []

    def query(_connection: object, statement: str, *_: object) -> list[tuple[Any, ...]]:
        sent.append(statement)
        return [(3,)] if '`mult`' in statement else [(0,)]

    monkeypatch.setattr(_profile, 'query', query)
    with pytest.raises(CopyError) as raised:
        _profile.measure_profile(_Mysql(), Path(), _DEFINITION)  # type: ignore[arg-type]  # a server stand-in
    assert str(raised.value).endswith('dump it again: mult (3 rows, the dump 0)')
    assert all(statement.startswith('SELECT COUNT(*) FROM') for statement in sent)


def _profile_args(directory: Path, profile: Path | None) -> argparse.Namespace:
    """Return the ``profile`` action's arguments."""
    return argparse.Namespace(dir=directory, profile=profile)


@pytest.mark.parametrize(
    'name',
    ['definition.json', FACTS_FILE, 'rows/mult.tsv', 'verified/opus_probe.json'],
    ids=['definition', 'facts', 'row-file', 'verification'],
)
def test_a_profile_path_that_is_a_file_of_the_dump_is_refused(tmp_path: Path, name: str) -> None:
    """Writing the profile there would destroy the dump or its records."""
    with pytest.raises(CopyError, match='names a file of the dump'):
        _cli._profile_path(_profile_args(tmp_path, tmp_path / name))


@pytest.mark.parametrize(
    ('name', 'expected'),
    [(None, PROFILE_FILE), ('other_profile.json', 'other_profile.json')],
    ids=['default', 'named'],
)
def test_a_profile_path_of_its_own_is_taken(
    tmp_path: Path, name: str | None, expected: str
) -> None:
    """The dump's own profile file, or any other file that is not the dump's."""
    profile = None if name is None else tmp_path / name
    assert _cli._profile_path(_profile_args(tmp_path, profile)) == tmp_path / expected


def test_a_profile_that_is_not_one_is_refused_by_name(tmp_path: Path) -> None:
    """The command names the file rather than failing with a traceback."""
    path = tmp_path / 'profile.json'
    path.write_text('{}', encoding='utf-8')
    args = argparse.Namespace(dir=tmp_path, profile=path)
    with pytest.raises(CopyError, match=r'profile\.json is not a text profile'):
        _cli._text_profile(args, _DEFINITION)


# The commands' locks and result files.


class _LockedMysql:
    """A MySQL server whose web-runs lock records its use."""

    def __init__(self, events: list[Any]) -> None:
        """Hold the events."""
        self.events = events

    @contextlib.contextmanager
    def web_runs_held(self, *, exclusive: bool) -> Iterator[None]:
        """Record the lock taken and released."""
        self.events.append(('mysql lock', exclusive))
        yield
        self.events.append('mysql unlock')


class _LockedPostgres:
    """A PostgreSQL server whose harness lock records its use."""

    def __init__(self, events: list[Any]) -> None:
        """Hold the events."""
        self.events = events

    @contextlib.contextmanager
    def held(self) -> Iterator[None]:
        """Record the lock taken and released."""
        self.events.append('postgresql lock')
        yield
        self.events.append('postgresql unlock')


def _commands(monkeypatch: pytest.MonkeyPatch, events: list[Any], *, appendable: bool) -> None:
    """Stand in for the servers and everything the load commands call but the lock."""

    def require(_label: object, _environment: object) -> None:
        events.append('appendable')
        if not appendable:
            raise ResultError('the result file is pinned to another server version')

    def load_mysql(*_: object, before_change: Any, **__: object) -> MysqlLoad:
        events.append('load')
        before_change()
        return MysqlLoad(schema='s_reload')

    def load_postgresql(*_: object, before_change: Any, **__: object) -> PostgresLoad:
        events.append('load')
        before_change()
        return PostgresLoad(database='db', text_collation=_C_DEFINITION)

    monkeypatch.setattr(_cli, '_mysql_server', lambda: _LockedMysql(events))
    monkeypatch.setattr(_cli, '_postgres_server', lambda _file: _LockedPostgres(events))
    monkeypatch.setattr(_cli, 'SchemaDefinition', _Loads(_DEFINITION))
    monkeypatch.setattr(_cli, '_text_profile', lambda *_: (Path('p.json'), _EMPTY_PROFILE))
    monkeypatch.setattr(_cli, 'file_digest', lambda _path: 'profile')
    monkeypatch.setattr(_cli, 'host_environment', dict)
    monkeypatch.setattr(_cli, 'mysql_environment', lambda _server: {})
    monkeypatch.setattr(_cli, 'postgres_environment', lambda _server: {})
    monkeypatch.setattr(_cli, 'require_appendable', require)
    monkeypatch.setattr(_cli, 'load_mysql', load_mysql)
    monkeypatch.setattr(_cli, 'load_postgresql', load_postgresql)

    def drop_reload(*_: object) -> bool:
        events.append('drop')
        return True

    monkeypatch.setattr(_cli, 'drop_reload', drop_reload)
    monkeypatch.setattr(_cli, 'forget_verifications', lambda *_: events.append('forget'))
    monkeypatch.setattr(_cli, 'mysql_sizes', lambda *_: {})
    monkeypatch.setattr(_cli, 'postgres_sizes', lambda *_: {})
    monkeypatch.setattr(_cli, '_record', lambda *_: Path('result.json'))


@pytest.mark.parametrize(
    ('action', 'locked', 'unlocked'),
    [
        ('load-mysql', ('mysql lock', True), 'mysql unlock'),
        ('load-postgresql', 'postgresql lock', 'postgresql unlock'),
    ],
)
def test_a_load_holds_its_servers_lock_and_forgets_the_verification_inside_it(
    monkeypatch: pytest.MonkeyPatch, action: str, locked: Any, unlocked: str
) -> None:
    """MySQL's is held exclusive, so no other command that takes it reads the copy meanwhile."""
    events: list[Any] = []
    _commands(monkeypatch, events, appendable=True)
    _cli.main([action, '--dir', 'copy', *_LABEL])
    assert events == [locked, 'appendable', 'load', 'forget', unlocked]


@pytest.mark.parametrize('action', ['load-mysql', 'load-postgresql'])
def test_a_label_that_would_refuse_the_run_is_refused_before_the_load(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """The copy is not changed for a run that could not be recorded."""
    events: list[Any] = []
    _commands(monkeypatch, events, appendable=False)
    with pytest.raises(SystemExit, match=f'{action}: the result file is pinned'):
        _cli.main([action, '--dir', 'copy', *_LABEL])
    assert 'load' not in events
    assert 'forget' not in events


def test_drop_reload_holds_the_mysql_lock_exclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    """A command that holds the lock while it reads the reload cannot lose it to the drop."""
    events: list[Any] = []
    _commands(monkeypatch, events, appendable=True)
    _cli.main(['drop-reload', '--dir', 'copy'])
    assert events == [('mysql lock', True), 'forget', 'drop', 'mysql unlock']


def test_verify_holds_both_locks_from_forgetting_to_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No load or drop can change a copy between its reads and its record."""
    events: list[Any] = []
    _commands(monkeypatch, events, appendable=True)

    def verify_held(**_: object) -> str:
        events.append('verify')
        return 'verified'

    monkeypatch.setattr(_cli, '_verify_held', verify_held)
    _cli.main(['verify', '--dir', 'copy'])
    assert events == [
        ('mysql lock', True),
        'postgresql lock',
        'verify',
        'postgresql unlock',
        'mysql unlock',
    ]


def test_verify_refuses_a_copy_whose_saved_rows_wait_before_forgetting_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The verification a web run needs to put the rows back is kept, under both locks."""
    events: list[Any] = []
    _commands(monkeypatch, events, appendable=True)

    def saved_rows(_postgres: object, database: str, schema: str) -> str:
        events.append(('saved rows', database, schema))
        return f'{schema}_bench_web_saved'

    monkeypatch.setattr(_cli, '_saved_rows', saved_rows)
    with pytest.raises(SystemExit) as raised:
        _cli.main(['verify', '--dir', 'copy'])
    message = str(raised.value)
    assert f'schema {_DEFINITION.schema}_bench_web_saved of database' in message
    assert 'the verification is left as it was' in message
    assert 'python -m benchmarks.bench_web --brand postgresql --database' in message
    assert 'with the other options of the run that saved them' in message
    assert events == [
        ('mysql lock', True),
        'postgresql lock',
        ('saved rows', DEFAULT_DATABASE, _DEFINITION.schema),
    ]


class _SavedRowsServer:
    """A PostgreSQL server holding the databases named, answering each statement it is sent."""

    def __init__(self, databases: set[str]) -> None:
        """Hold the databases and the connections made."""
        self.databases = databases
        self.connected: list[str | None] = []

    @contextlib.contextmanager
    def connect(self, database: str | None = None) -> Iterator[_SavedRowsServer]:
        """Record the connection."""
        self.connected.append(database)
        yield self

    def execute(self, _statement: str, parameters: list[Any]) -> _Result:
        """Answer whether the database exists."""
        return _Result((1,) if parameters[0] in self.databases else None)


def test_a_database_that_does_not_exist_holds_no_saved_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is not connected to; verify then names it as absent."""
    monkeypatch.setattr(_cli, 'pending_saved_rows', lambda *_: pytest.fail('read the copy'))
    server = _SavedRowsServer(set())
    assert _cli._saved_rows(server, 'db', 's') is None  # type: ignore[arg-type]
    assert server.connected == [None]


def test_the_saved_rows_of_an_existing_database_are_read_in_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copy's own database holds the saved schema."""
    monkeypatch.setattr(_cli, 'pending_saved_rows', lambda _c, schema: f'{schema}_saved')
    server = _SavedRowsServer({'db'})
    assert _cli._saved_rows(server, 'db', 's') == 's_saved'  # type: ignore[arg-type]
    assert server.connected == [None, 'db']


# The verification record.


def test_a_verification_that_fails_to_write_leaves_no_part_of_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record is renamed into place whole; a failed write removes its partial file."""

    def full(self: Path, *_: object, **__: object) -> None:
        Path.write_bytes(self, b'{"mis')
        raise OSError(27, 'File too large')

    write_verification(tmp_path, 'db', {'mismatches': []})
    monkeypatch.setattr(Path, 'write_text', full)
    with pytest.raises(OSError, match='File too large'):
        write_verification(tmp_path, 'db', {'mismatches': ['a difference']})
    assert sorted(path.name for path in (tmp_path / 'verified').iterdir()) == ['db.json']
    assert (tmp_path / 'verified' / 'db.json').read_text(encoding='utf-8') == (
        '{\n "mismatches": []\n}\n'
    )


# Values and modules that would otherwise end in a traceback.


@pytest.mark.parametrize(
    'column_type', ['int(10) unsigned zerofill', 'bigint unsigned', 'int unsigned']
)
def test_an_unsigned_column_is_unsigned_whatever_follows_the_word(column_type: str) -> None:
    """MySQL writes ``zerofill`` after ``unsigned``, and a zerofill column is unsigned."""
    data_type = column_type.split('(')[0].split()[0]
    column = _definition.Column(
        name='n', column_type=column_type, data_type=data_type, nullable=False
    )
    assert column.unsigned


@pytest.mark.parametrize(
    'column_type', ['decimal(10,2)', 'decimal(10,2) unsigned', 'decimal(10,2) unsigned zerofill']
)
def test_a_decimals_digits_are_read_whatever_follows_them(column_type: str) -> None:
    """The precision and scale lead the type."""
    column = _definition.Column(
        name='d', column_type=column_type, data_type='decimal', nullable=False
    )
    assert column.decimal_digits == (10, 2)


def test_a_mult_id_too_long_to_convert_counts_as_larger_than_every_type() -> None:
    """Python refuses to convert thousands of digits; the value is wider than any type anyway."""
    measured = integer_text(iter(['7', '9' * 5000, '1' * DIGITS_CONVERTED]))
    assert (measured.not_integer, measured.largest) == (0, 10**DIGITS_CONVERTED)


def test_importing_the_command_module_runs_no_command() -> None:
    """Only ``python -m benchmarks.brand_copy`` runs it."""
    namespace = runpy.run_module('benchmarks.brand_copy.__main__', run_name='imported')
    assert callable(namespace['main'])
