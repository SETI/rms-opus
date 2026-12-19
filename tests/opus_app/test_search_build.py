"""How a search's build waits for another build's row lock, statement by statement, on MySQL.

These need no database server: a stand-in for Django's connection records each statement
and fails the one a test names. On MySQL the session's lock wait is read and raised before
the build's ``try``, so an error from either statement leaves the build; inside it, a lock
wait that timed out or another database error is logged and answered with None; the wait
is set back in its ``finally``, and a connection that cannot take that is closed. After
the commit, on either brand, an error getting the statistics refresh's cursor is logged
and the build's count stands.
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
        try:
            yield
        except BaseException:
            events.append('rollback')
            raise
        events.append('commit')

    select = sql_builder.Select()
    select.add_from('obs_general')
    order = [(sql_builder.column('id', 'obs_general'), False)]
    fake = _Connection(events)
    monkeypatch.setattr(transaction, 'atomic', atomic)
    monkeypatch.setattr(search_views, 'connection', fake)
    monkeypatch.setattr(search_views, '_search_select', lambda selections, extras: (select, order))
    return fake


def _build() -> int | None:
    """Build the search."""
    return search_views._build_search_results(_SEARCH_ID, _DIGEST, {}, {}, None)


def _kinds(events: list[str]) -> list[str]:
    """Return each event as the start of its statement, or the boundary it is."""
    starts = [_READ_WAIT, _SET_WAIT, _LOCK_ROW, _INSERT, _UPDATE]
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
