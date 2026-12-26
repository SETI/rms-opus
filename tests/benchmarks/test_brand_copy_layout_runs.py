"""The application layout in the commands that run it: the load, verify, and their sessions.

Each server is a stand-in that records what it is sent, so that the order of a run's
statements, and which checks a run takes, can be seen without a server.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from benchmarks.brand_copy import CopyError, _cli, _dump, _mysql_load, _postgres, _verify
from benchmarks.brand_copy._definition import UTC_SESSION, SchemaDefinition
from benchmarks.brand_copy._layout import STORED_TEXT_FAILURE, ApplicationLayout
from benchmarks.brand_copy._postgres import (
    SAVED_MARK,
    SAVED_SUFFIX,
    UTC_TIME_ZONE,
    PostgresLoadOptions,
    load_postgresql,
)
from benchmarks.brand_copy._text_profile import TextProfile
from benchmarks.brand_copy._verify import Verification
from tests.benchmarks.test_brand_copy_layout import _FULL, _layout
from tests.benchmarks.test_brand_copy_layout import _dump as _write_dump

if TYPE_CHECKING:
    from collections.abc import Iterator

#: The index-build settings the stand-in servers report and the definitions record.
_INDEX_BUILD = {
    'innodb_ddl_buffer_size': 1 << 20,
    'innodb_buffer_pool_size': 128 << 20,
    'innodb_ddl_threads': 4,
}

_EMPTY_PROFILE = TextProfile.from_json(json.dumps({'schema': 's', 'tables': {}}))


class _Result:
    """One statement's rows."""

    def __init__(self, row: tuple[Any, ...] | None) -> None:
        """Hold the row."""
        self.row = row

    def fetchone(self) -> tuple[Any, ...] | None:
        """Return the row."""
        return self.row


class _Postgres:
    """A PostgreSQL server and its one connection, answering as an empty database would.

    The stored-text statement of ``broken`` answers one value outside ASCII in its first
    column; every other table's answers zeros.
    """

    def __init__(self, broken: str) -> None:
        """Hold the table to break and the statements sent."""
        self.broken = broken
        self.sent: list[str] = []

    @contextlib.contextmanager
    def connect(self, _database: str | None = None) -> Iterator[_Postgres]:
        """Stand in for the server's connection."""
        yield self

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        """Stand in for a transaction."""
        yield

    def execute(self, statement: str, _parameters: list[Any] | None = None) -> _Result:
        """Record the statement and answer it."""
        self.sent.append(statement)
        if statement.startswith('SELECT 1 FROM pg_database'):
            return _Result((1,))
        if 'pg_wal_lsn_diff' in statement:
            return _Result(('0/0', 0))
        if 'pg_current_wal_insert_lsn' in statement:
            return _Result(('0/0',))
        if 'FROM pg_collation co' in statement:
            return _Result(('s', 'c', 'i', 'und-u-ks-level1', False, '1'))
        if statement.startswith('SHOW'):
            return _Result(('2MB',))
        if 'count(*) FILTER' in statement:
            counts = [0] * statement.count('count(*)')
            if statement.endswith(f'"{self.broken}"'):
                counts[0] = 1
            return _Result(tuple(counts))
        return _Result(None)


def _no_rows(*_: object) -> None:
    """Stand in for ``COPY``, which has no rows to send."""


def _no_fingerprint(*_: object) -> str:
    """Stand in for the dump's fingerprint."""
    return 'dump'


def test_the_load_fails_on_stored_text_before_any_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-ASCII ``icu_level1`` value stops the load: no index, no completion record."""
    monkeypatch.setattr(_postgres, '_copy_rows', _no_rows)
    monkeypatch.setattr(_postgres, 'dump_fingerprint', _no_fingerprint)
    definition = dataclasses.replace(_FULL, index_build=_INDEX_BUILD)
    server = _Postgres(broken='param_info')
    options = PostgresLoadOptions(database='db', layout=_layout(tmp_path))
    with pytest.raises(CopyError) as raised:
        load_postgresql(server, tmp_path, definition, _EMPTY_PROFILE, options)  # type: ignore[arg-type]  # a server stand-in
    assert str(raised.value) == (
        STORED_TEXT_FAILURE + '\nicu_level1 column param_info.category_name: 1 values hold '
        'a character outside ASCII'
    )
    assert not any('INDEX' in statement for statement in server.sent)
    assert not any(statement.startswith('COMMENT ON SCHEMA') for statement in server.sent)
    assert server.sent[1] == UTC_TIME_ZONE


def test_the_load_sets_its_session_to_utc_before_anything_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In one collation too, the load's own connection sets the time zone first.

    The stand-in has no collation ``C``, which stops the load at its first check.
    """
    monkeypatch.setattr(_postgres, '_copy_rows', _no_rows)
    monkeypatch.setattr(_postgres, 'dump_fingerprint', _no_fingerprint)
    definition = dataclasses.replace(_FULL, index_build=_INDEX_BUILD)
    server = _Postgres(broken='mult')
    with pytest.raises(CopyError, match="no collation 'C'"):
        load_postgresql(server, tmp_path, definition, _EMPTY_PROFILE, PostgresLoadOptions())  # type: ignore[arg-type]  # a server stand-in
    assert server.sent[0].startswith('SELECT 1 FROM pg_database')
    assert server.sent[1] == UTC_TIME_ZONE


class _Replacing(_Postgres):
    """A server whose copy exists, beside a web run's saved schema holding `pending` marks."""

    def __init__(self, pending: int) -> None:
        """Hold the marks the saved schema's mark table holds."""
        super().__init__(broken='param_info')
        self.pending = pending

    def execute(self, statement: str, _parameters: list[Any] | None = None) -> _Result:
        """Answer that the copy's schema and the saved schema's mark table exist."""
        if statement.startswith('SELECT 1 FROM pg_namespace'):
            self.sent.append(statement)
            return _Result((1,))
        if statement.startswith('SELECT 1 FROM information_schema.tables'):
            self.sent.append(statement)
            return _Result((1,))
        if statement.startswith('SELECT COUNT(*) FROM') and SAVED_MARK in statement:
            self.sent.append(statement)
            return _Result((self.pending,))
        return super().execute(statement, _parameters)


@pytest.mark.parametrize('pending', [1, 0], ids=['pending', 'put-back'])
def test_a_replacement_waits_for_a_web_runs_saved_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pending: int
) -> None:
    """The saved rows may be the only copy of the rows before the run: the copy is not dropped."""
    monkeypatch.setattr(_postgres, '_copy_rows', _no_rows)
    monkeypatch.setattr(_postgres, 'dump_fingerprint', _no_fingerprint)
    definition = dataclasses.replace(_FULL, index_build=_INDEX_BUILD)
    server = _Replacing(pending)
    options = PostgresLoadOptions(database='db', layout=_layout(tmp_path), replace=True)
    with pytest.raises(CopyError) as raised:
        load_postgresql(server, tmp_path, definition, _EMPTY_PROFILE, options)  # type: ignore[arg-type]  # a server stand-in
    dropped = [statement for statement in server.sent if statement.startswith('DROP SCHEMA')]
    if pending:
        saved = f'{definition.schema}{SAVED_SUFFIX}'
        assert f'schema {saved} of database db holds the rows of schema' in str(raised.value)
        assert (
            f'`python -m benchmarks.bench_web --brand postgresql --database db --copy {tmp_path}`'
            in str(raised.value)
        )
        assert dropped == []
    else:
        assert str(raised.value).startswith(STORED_TEXT_FAILURE)
        assert dropped == [f'DROP SCHEMA "{definition.schema}" CASCADE']


class _Unreachable:
    """A server the test fails on reaching."""

    def connect(self, *_: object) -> None:
        """Fail."""
        pytest.fail('the load reached the server')


def test_a_mult_value_its_type_cannot_hold_fails_the_load_before_any_server(
    tmp_path: Path,
) -> None:
    """The type is settled from the dump alone."""
    layout = dataclasses.replace(
        _layout(tmp_path), mult_id_largest={'obs_mission_cassini.rev_no': 32_768}
    )
    options = PostgresLoadOptions(database='db', layout=layout)
    with pytest.raises(CopyError, match=r'obs_mission_cassini\.rev_no holds a value larger'):
        load_postgresql(_Unreachable(), tmp_path, _FULL, _EMPTY_PROFILE, options)  # type: ignore[arg-type]  # a server stand-in


# The MySQL sessions that write or read the copy's values as text.


class _StopError(Exception):
    """Ends a run once the statement under test has been sent."""


class _MysqlConnection:
    """A MySQL connection that is only closed."""

    def close(self) -> None:
        """Close."""


class _Mysql:
    """A MySQL server whose connections are only closed, and whose lock is always free."""

    def connect(self) -> _MysqlConnection:
        """Open a connection."""
        return _MysqlConnection()

    @contextlib.contextmanager
    def web_runs_held(self, *, exclusive: bool) -> Iterator[None]:
        """Stand in for the web-runs lock."""
        del exclusive
        yield


def creatable(definition: SchemaDefinition) -> SchemaDefinition:
    """Give each table of a definition a ``CREATE TABLE`` as ``SHOW CREATE TABLE`` begins one."""
    return dataclasses.replace(
        definition,
        tables=tuple(
            dataclasses.replace(
                table, create_statement=f'CREATE TABLE `{table.name}` (\n  `id` int\n)'
            )
            for table in definition.tables
        ),
    )


def _stop_at_utc(sent: list[str]) -> Any:
    """Return a ``query`` that records each statement and stops the run at the time zone."""

    def query(_connection: object, statement: str, *_: object) -> list[Any]:
        sent.append(statement)
        if statement == UTC_SESSION:
            raise _StopError
        return []

    return query


def test_the_dump_reads_in_utc_before_any_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its session's first statement is the time zone."""
    sent: list[str] = []
    monkeypatch.setattr(_dump, 'query', _stop_at_utc(sent))
    with pytest.raises(_StopError):
        _dump.dump_schema(_Mysql(), 's', tmp_path / 'dump')  # type: ignore[arg-type]  # a server stand-in
    assert sent == [UTC_SESSION]


def test_the_mysql_digest_reads_in_utc_before_any_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its session's first statement is the time zone."""
    sent: list[str] = []
    monkeypatch.setattr(_verify, 'query', _stop_at_utc(sent))
    with pytest.raises(_StopError):
        _verify.digest_mysql(_Mysql(), 's', _FULL)  # type: ignore[arg-type]  # a server stand-in
    assert sent == [UTC_SESSION]


def test_the_mysql_reload_writes_in_utc_before_any_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The time zone is set after the schema is chosen and before any table is created."""
    sent: list[str] = []
    monkeypatch.setattr(_mysql_load, 'query', _stop_at_utc(sent))
    monkeypatch.setattr(_mysql_load, 'connect_local_infile', lambda _server: _MysqlConnection())
    monkeypatch.setattr(_mysql_load, 'read_index_build', lambda _connection: _INDEX_BUILD)
    monkeypatch.setattr(_mysql_load, 'schema_exists', lambda _connection, _schema: False)
    monkeypatch.setattr(_mysql_load, 'dump_fingerprint', _no_fingerprint)
    definition = creatable(dataclasses.replace(_FULL, index_build=_INDEX_BUILD))
    with pytest.raises(_StopError):
        _mysql_load.load_mysql(_Mysql(), tmp_path, definition)  # type: ignore[arg-type]  # a server stand-in
    assert sent[-1] == UTC_SESSION
    assert not any(statement.startswith('CREATE TABLE') for statement in sent)


# Which checks verify takes, by the record the copy's load left.


_DEFINITION_ENTRIES = {
    'provider': 'icu',
    'locale': 'und-u-ks-level1',
    'deterministic': False,
    'version': '1',
}
_C_DEFINITION = {**_DEFINITION_ENTRIES, 'schema': 'pg_catalog', 'name': 'C', 'provider': 'libc'}
_ICU_DEFINITION = {**_DEFINITION_ENTRIES, 'schema': 's', 'name': 'case_accent_insensitive'}


class _PostgresServer:
    """A PostgreSQL server whose connections are only opened."""

    config = SimpleNamespace(datadir=Path('/pg/data'))

    @contextlib.contextmanager
    def connect(self, _database: str | None = None) -> Iterator[None]:
        """Open a connection."""
        yield

    @contextlib.contextmanager
    def held(self) -> Iterator[None]:
        """Stand in for the harness lock."""
        yield


def _run_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: dict[str, Any]
) -> tuple[list[str], dict[str, Any]]:
    """Run ``verify`` on stand-ins, its PostgreSQL copy's load having left a record.

    Returns:
        The checks it called, in order, and the verification record it wrote.
    """
    called: list[str] = []
    written: dict[str, Any] = {}

    def checked(name: str, answer: Any = None) -> Any:
        def check(*arguments: Any) -> Any:
            called.append(name)
            if name in ('digest_postgresql', 'postgres_structure_problems'):
                written[f'{name}.layout'] = arguments[-1]
            return [] if answer is None else answer

        return check

    def write(_directory: Path, _database: str, verification: dict[str, Any]) -> Path:
        written.update(verification)
        return tmp_path / 'verified.json'

    directory = _write_dump(tmp_path)
    (directory / 'text_profile.json').write_text('{}', encoding='utf-8')
    for name in (
        'mysql_structure_problems',
        'postgres_structure_problems',
        'collation_problems',
        'application_layout_problems',
        'stored_text_problems',
        'mysql_bitwise',
    ):
        monkeypatch.setattr(_cli, name, checked(name))
    for name in ('digest_mysql', 'digest_postgresql', 'postgres_text_collations'):
        monkeypatch.setattr(_cli, name, checked(name, {}))
    monkeypatch.setattr(_cli, 'read_postgres_catalog', checked('read_postgres_catalog', object()))
    monkeypatch.setattr(_cli, 'compare', lambda *_: Verification())
    monkeypatch.setattr(_cli, 'SchemaDefinition', _Loads(_FULL))
    monkeypatch.setattr(_cli, 'TextProfile', _Loads(_EMPTY_PROFILE))
    monkeypatch.setattr(_cli, 'file_digest', lambda _path: 'profile')
    monkeypatch.setattr(_cli, 'dump_fingerprint', _no_fingerprint)
    monkeypatch.setattr(_cli, '_mysql_server', _Mysql)
    monkeypatch.setattr(_cli, '_postgres_server', lambda _server_file: _PostgresServer())
    monkeypatch.setattr(_cli, '_absent', lambda *_: [])
    monkeypatch.setattr(_cli, '_saved_rows', lambda *_: None)
    monkeypatch.setattr(_cli, 'read_mysql_completion', lambda *_: {'dump': 'dump'})
    monkeypatch.setattr(_cli, 'read_postgres_completion', lambda *_: record)
    monkeypatch.setattr(_cli, 'write_verification', write)
    _cli.main(['verify', '--dir', str(directory)])
    return called, written


class _Loads:
    """Stands in for a class whose ``load`` reads a file, answering one value."""

    def __init__(self, value: Any) -> None:
        """Hold the value."""
        self.value = value

    def load(self, *_: object) -> Any:
        """Return the value."""
        return self.value


def test_verify_checks_a_copy_in_the_layout_by_its_classes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The layout's checks run, the stored text is counted, and the layout reaches each digest."""
    record = {
        'dump': 'dump',
        'profile': 'profile',
        'layout': 'application',
        'collations': {'c_upper': _C_DEFINITION, 'icu_level1': _ICU_DEFINITION},
    }
    called, written = _run_verify(tmp_path, monkeypatch, record)
    assert 'collation_problems' not in called
    assert called.index('application_layout_problems') < called.index('stored_text_problems')
    assert isinstance(written['digest_postgresql.layout'], ApplicationLayout)
    assert isinstance(written['postgres_structure_problems.layout'], ApplicationLayout)
    assert written['text_collation'] == 'application'
    assert written['column_class_counts']['icu_level1'] == 5


def test_verify_checks_a_copy_with_an_older_record_by_its_one_collation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record without a layout takes the single-collation path, reading no layout."""
    record = {
        'dump': 'dump',
        'profile': 'profile',
        'text_collation': 'C',
        'text_collation_definition': _C_DEFINITION,
    }
    monkeypatch.setattr(ApplicationLayout, 'read', _Unreachable().connect)
    called, written = _run_verify(tmp_path, monkeypatch, record)
    assert 'collation_problems' in called
    assert 'application_layout_problems' not in called
    assert 'stored_text_problems' not in called
    assert written['digest_postgresql.layout'] is None
    assert written['postgres_structure_problems.layout'] is None
    assert written['text_collation'] == 'C'
    assert 'column_classes' not in written
