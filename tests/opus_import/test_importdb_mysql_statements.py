"""What the MySQL brand's statement sites send, against a stand-in connection.

Most of these are sites the import suite's own server never reaches: it already has
``local_infile`` on and no binary log, and no test there names a server directory for
index sorts, refuses a schema except as absent, or fails to reach its server. The rest
are the sites whose commit is a choice -- a session setting that must not commit, and a
streamed read that commits only outside a transaction. Each test pins the statements,
their order and the commits; the stand-in records every cursor, statement, fetch and
commit in one list, in the order they happen.
"""

from __future__ import annotations

import warnings
from typing import Any

import pytest

from opus_import.importdb.bulk_load import BULK_LOAD_PATH_INSERT
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.settings import ConnectionSettings
from opus_import.importdb.super import ImportDBSuper

MySQLdb = pytest.importorskip('MySQLdb')

from opus_import.importdb.mysql import ImportDBMySQL  # noqa: E402 - follows the skip

_REFUSED = MySQLdb.OperationalError(1227, 'Access denied')


class _Cursor:
    """A cursor recording into its connection's event list."""

    def __init__(self, conn: _Connection) -> None:
        self._conn = conn
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> _Cursor:
        self._conn.events.append('open')
        return self

    def __exit__(self, *exc: object) -> None:
        self._conn.events.append('close')

    def execute(self, cmd: str, param_list: Any = None) -> None:
        self._conn.events.append(f'execute {cmd} {param_list}')
        for prefix, error in self._conn.refusals.items():
            if cmd.startswith(prefix):
                refusal = error.pop(0) if isinstance(error, list) else error
                if refusal is not None:
                    raise refusal
        self._rows = next(
            (rows for prefix, rows in self._conn.answers.items() if cmd.startswith(prefix)), []
        )

    def fetchall(self) -> list[tuple[Any, ...]]:
        self._conn.events.append('fetchall')
        return self._rows

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        self._conn.events.append('fetchmany')
        rows, self._rows = self._rows, []
        return rows


class _Connection:
    """A MySQLdb connection's stand-in, answering and refusing statements by prefix."""

    def __init__(
        self,
        answers: dict[str, list[tuple[Any, ...]]] | None = None,
        refusals: dict[str, Any] | None = None,
    ) -> None:
        self.answers = answers or {}
        self.refusals = refusals or {}
        self.events: list[str] = []

    def cursor(self, cursor_class: Any = None) -> _Cursor:
        return _Cursor(self)

    def commit(self) -> None:
        self.events.append('commit')

    def rollback(self) -> None:
        self.events.append('rollback')

    @staticmethod
    def fileno() -> None:
        """Hold no socket, so a pool worker forked later in this process closes nothing."""
        return None


class _Logger:
    """A logger keeping every message by level."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def log(self, level: str, message: str) -> None:
        self.messages.append((level, message))


def _connected(conn: _Connection, logger: _Logger | None = None) -> ImportDBMySQL:
    """Return an ImportDBMySQL over a stand-in connection, without connecting."""
    db = ImportDBMySQL.__new__(ImportDBMySQL)
    ImportDBSuper.__init__(
        db, ConnectionSettings('host', 'db', 'schema', 'user', 'password'), logger=logger
    )
    db.conn = conn
    db.bulk_load_path = BULK_LOAD_PATH_INSERT
    db._ddl_buffer_bounds = None
    db._ddl_buffer_size = None
    return db


def _one_statement(cmd: str) -> list[str]:
    """Return the events of one statement run outside a transaction."""
    return ['open', f'execute {cmd}', 'commit', 'close']


def _query(cmd: str) -> list[str]:
    """Return the events of one query whose rows are read, outside a transaction."""
    return ['open', f'execute {cmd} None', 'fetchall', 'close', 'commit']


_SETTINGS_QUERY = 'SELECT @@GLOBAL.local_infile, @@GLOBAL.log_bin'


def test_an_import_session_turns_on_local_files_and_skips_the_binary_log() -> None:
    """Each setting is its own statement, committed, after the query that reads both."""
    conn = _Connection({_SETTINGS_QUERY: [(0, 1)]})
    logger = _Logger()
    db = _connected(conn, logger)

    db._prepare_import_session()

    assert conn.events == [
        *_query(_SETTINGS_QUERY),
        *_one_statement('SET GLOBAL local_infile = ON None'),
        *_one_statement('SET sql_log_bin = 0 None'),
    ]
    assert db.bulk_load_path != BULK_LOAD_PATH_INSERT
    assert {level for level, _ in logger.messages} == {'info'}


def test_an_import_session_the_server_refuses_carries_on_reporting_why() -> None:
    """A refusal is the server's configuration: logged at info, never fatal, no commit."""
    conn = _Connection(
        {_SETTINGS_QUERY: [(0, 1)]},
        {'SET GLOBAL local_infile': _REFUSED, 'SET sql_log_bin': _REFUSED},
    )
    logger = _Logger()
    db = _connected(conn, logger)

    db._prepare_import_session()

    assert conn.events == [
        *_query(_SETTINGS_QUERY),
        'open',
        'execute SET GLOBAL local_infile = ON None',
        'close',
        'open',
        'execute SET sql_log_bin = 0 None',
        'close',
    ]
    assert db.bulk_load_path == BULK_LOAD_PATH_INSERT
    assert {level for level, _ in logger.messages} == {'info'}
    assert all('Access denied' in message for _, message in logger.messages)


_VARIABLES = (
    "SHOW VARIABLES WHERE `Variable_name` IN ('innodb_ddl_buffer_size', "
    "'innodb_ddl_threads', 'innodb_buffer_pool_size')"
)


def test_an_index_session_points_its_sorts_at_the_directory_given() -> None:
    conn = _Connection({'SHOW VARIABLES': [('innodb_buffer_pool_size', 1 << 30)]})
    db = _connected(conn)

    db._prepare_index_session(2, '/srv/sort')

    assert conn.events == [
        *_query(_VARIABLES),
        *_one_statement("SET SESSION innodb_tmpdir = %s ['/srv/sort']"),
    ]


def test_an_index_session_the_server_refuses_is_fatal() -> None:
    conn = _Connection({'SHOW VARIABLES': []}, {'SET SESSION innodb_tmpdir': _REFUSED})
    logger = _Logger()
    db = _connected(conn, logger)

    with pytest.raises(ImportDBError, match='Access denied'):
        db._prepare_index_session(2, '/srv/sort')

    assert conn.events[-1] == 'close'
    assert logger.messages == [
        ('fatal', "Failed to prepare the session for index builds: (1227, 'Access denied')")
    ]


def test_an_absent_schema_is_created_and_then_used() -> None:
    """The first ``USE`` fails as unknown, and is sent again once the schema exists."""
    unknown = MySQLdb.OperationalError(1049, "Unknown database 'schema'")
    conn = _Connection(refusals={'USE ': [unknown, None]})
    logger = _Logger()
    db = _connected(conn, logger)

    db._use_schema()

    assert conn.events == [
        'open',
        'execute USE `schema` None',
        'close',
        *_one_statement('CREATE DATABASE `schema` None'),
        *_one_statement('USE `schema` None'),
    ]
    assert logger.messages == [('warning', '  Created new database "schema"')]


def test_a_schema_the_server_refuses_otherwise_is_fatal() -> None:
    conn = _Connection(refusals={'USE ': _REFUSED})
    logger = _Logger()
    db = _connected(conn, logger)

    with pytest.raises(ImportDBError, match='Access denied') as raised:
        db._use_schema()

    assert raised.value.__cause__ is _REFUSED
    assert logger.messages == [
        ('fatal', 'Unable to use existing database "schema": (1227, \'Access denied\')')
    ]


def test_an_unreachable_server_is_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    unreachable = MySQLdb.OperationalError(2005, "Unknown server host 'host'")

    def refuse(**kwargs: Any) -> None:
        raise unreachable

    monkeypatch.setattr(MySQLdb, 'connect', refuse)
    logger = _Logger()

    with pytest.raises(ImportDBError, match='Unknown server host') as raised:
        ImportDBMySQL(ConnectionSettings('host', 'db', 'schema', 'user', 'password'), logger=logger)

    assert raised.value.__cause__ is unreachable
    assert logger.messages[-1][0] == 'fatal'
    assert logger.messages[-1][1].startswith('Unable to connect to MySQL server "host": ')


def test_a_table_is_settled_by_analyze_table() -> None:
    """One statement, committed: InnoDB's reads depend on the key distribution alone."""
    conn = _Connection()
    db = _connected(conn)

    db.settle_table('obs_pds')

    assert conn.events == _one_statement('ANALYZE TABLE `obs_pds` None')


def test_an_idle_timeout_is_set_without_a_commit() -> None:
    """A session setting must not end a transaction the caller holds open."""
    conn = _Connection()
    db = _connected(conn)

    db.set_idle_timeout(600)

    assert conn.events == ['open', 'execute SET SESSION wait_timeout = %s [600]', 'close']


@pytest.mark.parametrize('in_transaction', [False, True], ids=['outside', 'inside'])
def test_a_streamed_select_commits_after_its_cursor_only_outside_a_transaction(
    in_transaction: bool,
) -> None:
    conn = _Connection({'SELECT `a` FROM `t`': [(1,), (2,)]})
    db = _connected(conn)
    db._in_transaction = in_transaction

    assert list(db.stream_select('`a` FROM `t`')) == [(1,), (2,)]

    events = ['open', 'execute SELECT `a` FROM `t` None', 'fetchmany', 'fetchmany', 'close']
    assert conn.events == events + ([] if in_transaction else ['commit'])


def test_only_the_drivers_errors_are_translated() -> None:
    db = _connected(_Connection())

    translated = db._translate_error(_REFUSED)

    assert isinstance(translated, ImportDBError)
    assert str(translated) == str(_REFUSED)
    assert db._translate_error(ValueError('not the driver')) is None


@pytest.mark.parametrize('given', [False, True], ids=['no-logger', 'logger'])
def test_an_operation_replaces_the_warning_handler_only_with_a_logger(given: bool) -> None:
    """A connection with no logger, such as an index-building sibling, leaves it alone."""
    db = _connected(_Connection(), _Logger() if given else None)
    before = warnings.showwarning

    with db._operation('test'):
        assert (warnings.showwarning is not before) == given

    assert warnings.showwarning is before
