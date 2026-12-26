"""How a search's build waits for another build's row lock and limits a regular expression.

These need no database server: a stand-in for Django's connection records each statement
and fails the one a test names. On MySQL the session's lock wait is read and raised before
the build's ``try``, so an error from either statement leaves the build; inside it, a lock
wait that timed out or another database error is logged and answered with None; the wait
is set back in its ``finally``, and a connection that cannot take that is closed. After
the commit, on either brand, an error getting the statistics refresh's cursor is logged
and the build's count stands.

A search holding a regular expression has its ``INSERT ... SELECT``, and the server's check
of its pattern, run in the dialect's time limit: on PostgreSQL a savepoint inside the
build's transaction that sets ``statement_timeout`` and sets it back, and on MySQL nothing,
so MySQL's statements are those of any other search. A build that runs out of time is
logged in one line and answered with None, its transaction rolled back.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from django.conf import settings
from django.db import DatabaseError, transaction

from opus_app.apps.search import views as search_views
from opus_app.apps.tools import sql_builder, sql_dialect

_SEARCH_ID = 12
_DIGEST = b'digest'

#: The statements a build runs, by the start of their text.
_READ_WAIT = 'SELECT @@SESSION.innodb_lock_wait_timeout'
_SET_WAIT = 'SET SESSION innodb_lock_wait_timeout'
_LOCK_ROW = 'SELECT result_count'
_INSERT = 'INSERT INTO'
_UPDATE = 'UPDATE user_searches'

#: The statements PostgreSQL's limits add, by the start of their text.
_SET_LOCK_WAIT = 'SET LOCAL lock_timeout'
_READ_TIME_LIMIT = "SELECT current_setting('statement_timeout')"
_SET_TIME_LIMIT = 'SET LOCAL statement_timeout'
_SET_TIME_LIMIT_BACK = "SELECT set_config('statement_timeout'"

#: The statement_timeout the build's transaction has before the regular expression's limit.
_PREVIOUS_TIME_LIMIT = '0'

#: A search holding a regular expression, and one holding none.
_REGEX_SEARCH = ({'obs_pds.note': ['quality']}, {'qtypes': {'obs_pds.note': ['regex']}})
_PLAIN_SEARCH = ({'obs_pds.note': ['quality']}, {'qtypes': {'obs_pds.note': ['contains']}})


class _DriverError(Exception):
    """A psycopg error as Django raises its own from it, carrying the SQLSTATE."""

    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def _postgresql_error(sqlstate: str) -> DatabaseError:
    """Return Django's error raised from a psycopg error of the SQLSTATE."""
    error = DatabaseError('canceling statement due to statement timeout')
    error.__cause__ = _DriverError(sqlstate)
    return error


class _Cursor:
    """A cursor recording each statement, failing the `failing`-th that starts with a text."""

    def __init__(self, connection: _Connection) -> None:
        self._connection = connection
        self.rowcount = 3

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        connection = self._connection
        connection.events.append(sql if params is None else f'{sql} % {params!r}')
        connection.last = sql
        for start, occurrence, error in connection.failures:
            if sql.startswith(start):
                connection.seen[start] = connection.seen.get(start, 0) + 1
                if connection.seen[start] == occurrence:
                    raise error

    def fetchone(self) -> tuple[Any, ...] | None:
        if self._connection.last.startswith(_READ_WAIT):
            return (50,)
        if self._connection.last.startswith(_READ_TIME_LIMIT):
            return (_PREVIOUS_TIME_LIMIT,)
        return self._connection.row


class _Connection:
    """Django's connection, as `_build_search_results` uses it."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.last = ''
        self.row: tuple[Any, ...] | None = (None, None, _DIGEST)
        self.failures: list[tuple[str, int, DatabaseError]] = []
        self.seen: dict[str, int] = {}
        self.cursors = 0
        self.failing_cursor: tuple[int, DatabaseError] | None = None
        self.atomic_depth = 0

    @property
    def in_atomic_block(self) -> bool:
        """Whether a stand-in atomic block is open, as PostgreSQL's limits ask."""
        return self.atomic_depth > 0

    def fail(self, start: str, error: DatabaseError, *, occurrence: int = 1) -> None:
        """Have the `occurrence`-th statement starting with `start` raise `error`."""
        self.failures.append((start, occurrence, error))

    def cursor(self) -> _Cursor:
        self.cursors += 1
        if self.failing_cursor is not None and self.failing_cursor[0] == self.cursors:
            raise self.failing_cursor[1]
        return _Cursor(self)

    def close(self) -> None:
        self.events.append('close')


@pytest.fixture
def events() -> list[str]:
    """The statements and transaction boundaries of one build, in order."""
    return []


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch, events: list[str]) -> _Connection:
    """Stand in for Django's connection and its transactions, and for the search's SELECT."""

    @contextmanager
    def atomic() -> Iterator[None]:
        events.append('begin')
        fake.atomic_depth += 1
        try:
            yield
        except BaseException:
            events.append('rollback')
            raise
        finally:
            fake.atomic_depth -= 1
        events.append('commit')

    def search_select(
        selections: dict[str, Any], extras: dict[str, Any]
    ) -> tuple[sql_builder.Select, list[tuple[Any, bool]]]:
        """Return a fresh statement each time, since the build adds its columns to it."""
        select = sql_builder.Select()
        select.add_from('obs_general')
        return select, [(sql_builder.column('id', 'obs_general'), False)]

    fake = _Connection(events)
    monkeypatch.setattr(transaction, 'atomic', atomic)
    monkeypatch.setattr(transaction, 'get_connection', lambda: fake)
    monkeypatch.setattr(search_views, 'connection', fake)
    monkeypatch.setattr(search_views, '_search_select', search_select)
    return fake


@pytest.fixture
def postgresql(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the build render and send PostgreSQL's statements."""
    dialect = sql_dialect.for_vendor('postgresql')
    monkeypatch.setattr(sql_dialect, 'current', lambda: dialect)


def _build(search: tuple[dict[str, Any], dict[str, Any]] = ({}, {})) -> int | None:
    """Build the search, given as its selections and extras."""
    selections, extras = search
    return search_views._build_search_results(_SEARCH_ID, _DIGEST, selections, extras, None)


def _kinds(events: list[str]) -> list[str]:
    """Return each event as the start of its statement, or the boundary it is."""
    starts = [
        _READ_WAIT,
        _SET_WAIT,
        _LOCK_ROW,
        _INSERT,
        _UPDATE,
        _SET_LOCK_WAIT,
        _READ_TIME_LIMIT,
        _SET_TIME_LIMIT,
        _SET_TIME_LIMIT_BACK,
    ]
    return [next((start for start in starts if event.startswith(start)), event) for event in events]


def test_a_build_raises_the_wait_around_its_transaction(
    connection: _Connection, events: list[str]
) -> None:
    """The wait is read and raised, the transaction writes the rows, and the wait goes back."""
    assert _build() == 3
    assert _kinds(events) == [
        _READ_WAIT,
        _SET_WAIT,
        'begin',
        _LOCK_ROW,
        _INSERT,
        _UPDATE,
        'commit',
        _SET_WAIT,
    ]
    assert events[1] == f'{_SET_WAIT} = %s % [{settings.SEARCH_BUILD_TIMEOUT}]'
    assert events[-1] == f'{_SET_WAIT} = %s % [50]'


def test_a_search_another_build_wrote_is_read_and_the_wait_goes_back(
    connection: _Connection, events: list[str]
) -> None:
    """The count the other build committed is returned, and nothing is written."""
    connection.row = (7, 'built', _DIGEST)
    assert _build() == 7
    assert _kinds(events) == [_READ_WAIT, _SET_WAIT, 'begin', _LOCK_ROW, 'commit', _SET_WAIT]


@pytest.mark.parametrize('failing', [_READ_WAIT, _SET_WAIT], ids=['read', 'raise'])
def test_a_failure_setting_the_wait_leaves_the_build(
    connection: _Connection, events: list[str], failing: str
) -> None:
    """Reading or raising the wait comes before the build's try, so its error propagates."""
    error = DatabaseError(2006, 'MySQL server has gone away')
    connection.fail(failing, error)
    with pytest.raises(DatabaseError) as raised:
        _build()
    assert raised.value is error
    assert 'begin' not in events


def test_a_lock_wait_that_times_out_is_none(
    connection: _Connection, events: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """MySQL's error 1205 is logged as a timed-out wait; the wait still goes back."""
    connection.fail(_LOCK_ROW, DatabaseError(1205, 'Lock wait timeout exceeded'))
    with caplog.at_level(logging.ERROR):
        assert _build() is None
    assert 'timed out after' in caplog.text
    assert _kinds(events)[-2:] == ['rollback', _SET_WAIT]


def test_another_database_error_is_none(
    connection: _Connection, events: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """Any other error in the transaction is logged with the statement; the wait goes back."""
    connection.fail(_INSERT, DatabaseError(1064, 'syntax'))
    with caplog.at_level(logging.ERROR):
        assert _build() is None
    assert 'failed' in caplog.text
    assert _kinds(events)[-2:] == ['rollback', _SET_WAIT]


def test_a_pruned_search_raises_and_the_wait_goes_back(
    connection: _Connection, events: list[str]
) -> None:
    """A row that is gone is the caller's to handle; the wait is still set back."""
    connection.row = None
    with pytest.raises(search_views._SearchPrunedError):
        _build()
    assert _kinds(events)[-2:] == ['rollback', _SET_WAIT]


def test_a_failed_restore_closes_the_connection(
    connection: _Connection, events: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """The build's answer stands; the connection that cannot take its wait back is closed."""
    connection.fail(_SET_WAIT, DatabaseError(2006, 'MySQL server has gone away'), occurrence=2)
    with caplog.at_level(logging.ERROR):
        assert _build() == 3
    assert '_build_search_results: could not restore the lock wait; reconnecting' in caplog.text
    assert events[-1] == 'close'


@pytest.mark.parametrize('vendor', ['mysql', 'postgresql'])
def test_a_refresh_whose_cursor_fails_leaves_the_count(
    monkeypatch: pytest.MonkeyPatch,
    connection: _Connection,
    caplog: pytest.LogCaptureFixture,
    vendor: str,
) -> None:
    """The rows are committed, so an error getting the statistics refresh's cursor is logged
    and the build's count returned, on either brand."""
    dialect = sql_dialect.for_vendor(vendor)
    monkeypatch.setattr(sql_dialect, 'current', lambda: dialect)
    monkeypatch.setattr(search_views, '_STATISTICS_REFRESH_ROWS', 3)
    connection.failing_cursor = (2, DatabaseError(2006, 'server has gone away'))
    with caplog.at_level(logging.ERROR):
        assert _build() == 3
    assert '_build_search_results: could not refresh the planner statistics' in caplog.text


@pytest.mark.parametrize(
    ('selections', 'extras', 'expected'),
    [
        ({}, {}, False),
        (*_PLAIN_SEARCH, False),
        (*_REGEX_SEARCH, True),
        ({'obs_pds.note': ['a', 'b']}, {'qtypes': {'obs_pds.note': ['begins', 'regex']}}, True),
        ({'obs_pds.note': ['a']}, {'qtypes': {'obs_pds.note': ['contains']}}, False),
        ({'obs_pds.bundle_id': ['a']}, {'qtypes': {'obs_pds.note': ['regex']}}, False),
        ({'obs_general.time1': ['2000']}, {'qtypes': {'obs_general.time': ['any']}}, False),
    ],
    ids=[
        'empty',
        'contains',
        'regex',
        'regex-second-clause',
        'no-regex',
        'regex-of-unconstrained-field',
        'range',
    ],
)
def test_a_search_carries_a_regex_when_a_constrained_field_has_that_query_type(
    selections: dict[str, Any], extras: dict[str, Any], expected: bool
) -> None:
    """Only the query types of the fields the search constrains count."""
    assert search_views._carries_regex(selections, extras) is expected


def test_mysql_sends_a_regex_search_as_any_other(
    connection: _Connection, events: list[str]
) -> None:
    """MySQL's time limit sends nothing, so a regular expression adds no statement."""
    assert _build(_PLAIN_SEARCH) == 3
    plain = list(events)
    events.clear()
    assert _build(_REGEX_SEARCH) == 3
    assert events == plain


def test_mysql_answers_a_match_out_of_time_as_any_failed_statement(
    connection: _Connection, events: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """MySQL's error 3699, a match stopped at regexp_time_limit, is logged with the statement
    and its trace, as any failed statement is; the wait still goes back."""
    connection.fail(_INSERT, DatabaseError(3699, 'Timeout exceeded in regular expression match.'))
    with caplog.at_level(logging.ERROR):
        assert _build(_REGEX_SEARCH) is None
    assert 'failed' in caplog.text
    assert caplog.records[0].exc_info is not None
    assert _kinds(events)[-2:] == ['rollback', _SET_WAIT]


@pytest.mark.usefixtures('postgresql')
def test_postgresql_limits_the_insert_of_a_regex_search_alone(
    connection: _Connection, events: list[str]
) -> None:
    """The INSERT runs in a savepoint that sets statement_timeout and sets it back after,
    inside the transaction that holds the row lock, so the UPDATE runs without the limit."""
    assert _build(_REGEX_SEARCH) == 3
    assert _kinds(events) == [
        'begin',
        _SET_LOCK_WAIT,
        _LOCK_ROW,
        'begin',
        _READ_TIME_LIMIT,
        _SET_TIME_LIMIT,
        _INSERT,
        _SET_TIME_LIMIT_BACK,
        'commit',
        _UPDATE,
        'commit',
    ]
    assert f'{_SET_TIME_LIMIT} = {settings.SEARCH_REGEX_TIME_LIMIT}' in events
    assert f"{_SET_TIME_LIMIT_BACK}, %s, true) % ['{_PREVIOUS_TIME_LIMIT}']" in events


@pytest.mark.usefixtures('postgresql')
def test_postgresql_sends_a_search_without_a_regex_unlimited(
    connection: _Connection, events: list[str]
) -> None:
    """A search holding no regular expression sends no time limit's statement."""
    assert _build(_PLAIN_SEARCH) == 3
    assert _kinds(events) == ['begin', _SET_LOCK_WAIT, _LOCK_ROW, _INSERT, _UPDATE, 'commit']


@pytest.mark.usefixtures('postgresql')
def test_a_regex_search_out_of_time_is_none_and_logged_in_one_line(
    connection: _Connection, events: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """The savepoint and the transaction roll back, so nothing is written and the row lock
    goes, and the time-out is one error line naming the search and the limit."""
    connection.fail(_INSERT, _postgresql_error('57014'))
    with caplog.at_level(logging.ERROR):
        assert _build(_REGEX_SEARCH) is None
    assert _kinds(events)[-4:] == [_SET_TIME_LIMIT, _INSERT, 'rollback', 'rollback']
    assert _UPDATE not in _kinds(events)
    assert [record.getMessage() for record in caplog.records] == [
        f'_build_search_results: search {_SEARCH_ID} ran out of its'
        f' {settings.SEARCH_REGEX_TIME_LIMIT} ms for a regular expression'
    ]
    assert caplog.records[0].exc_info is None


@pytest.mark.usefixtures('postgresql')
def test_a_search_without_a_regex_canceled_is_logged_as_any_failure(
    connection: _Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """A cancel the application did not ask for, such as the account's own limit, is a
    failed statement, logged with its trace."""
    connection.fail(_INSERT, _postgresql_error('57014'))
    with caplog.at_level(logging.ERROR):
        assert _build(_PLAIN_SEARCH) is None
    assert 'failed' in caplog.text
    assert caplog.records[0].exc_info is not None


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize('statement', [_LOCK_ROW, _UPDATE])
def test_a_regex_search_canceled_outside_its_insert_is_logged_as_any_failure(
    statement: str, connection: _Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """The time limit covers the INSERT alone, so a cancel of the row lock's statement or
    of the UPDATE is not the regular expression's, and is logged with its trace."""
    connection.fail(statement, _postgresql_error('57014'))
    with caplog.at_level(logging.ERROR):
        assert _build(_REGEX_SEARCH) is None
    assert 'failed' in caplog.text
    assert 'regular expression' not in caplog.text
    assert caplog.records[0].exc_info is not None


@pytest.fixture
def regex_checks() -> Iterator[None]:
    """Start and end with no pattern remembered as accepted."""
    search_views._server_accepts_regex.cache_clear()
    yield
    search_views._server_accepts_regex.cache_clear()


@pytest.mark.usefixtures('regex_checks')
def test_mysql_checks_a_pattern_with_its_one_statement(
    connection: _Connection, events: list[str]
) -> None:
    """MySQL compiles the pattern in one statement, with no time limit's."""
    assert search_views._server_accepts_regex('qual') is True
    assert events == ['SELECT REGEXP_LIKE("x", %s) % (\'qual\',)']


@pytest.mark.usefixtures('postgresql', 'regex_checks')
def test_postgresql_checks_a_pattern_within_the_time_limit(
    connection: _Connection, events: list[str]
) -> None:
    """The check's savepoint runs in a transaction that sets statement_timeout."""
    assert search_views._server_accepts_regex('qual') is True
    assert _kinds(events) == [
        'begin',
        _SET_TIME_LIMIT,
        'begin',
        """SELECT 'x' ~* %s COLLATE "C" % ('qual',)""",
        'commit',
        'commit',
    ]
    assert events[1] == f'{_SET_TIME_LIMIT} = {settings.SEARCH_REGEX_TIME_LIMIT}'


@pytest.mark.usefixtures('postgresql', 'regex_checks')
def test_a_pattern_the_server_cannot_compile_in_time_is_refused(
    connection: _Connection, events: list[str]
) -> None:
    """A check that runs out of time refuses the pattern, as a pattern the server refuses."""
    connection.fail("SELECT 'x'", _postgresql_error('57014'))
    assert search_views._valid_regex('qual') is None
    assert events[-2:] == ['rollback', 'rollback']
