"""Which cursor each statement of PostgreSQL's time and lock wait limits runs on.

These need no database server. A limit's ``SET LOCAL`` runs on the caller's cursor before
the caller's statements; inside an atomic block, the read of the setting's value and its
setting back run on a cursor the context opens and closes itself, so the caller's cursor
still holds its own statement's result when the context ends.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from django.db import DatabaseError, transaction

from opus_app.apps.tools import sql_dialect

_POSTGRESQL = sql_dialect.for_vendor('postgresql')

#: What the caller's own statement returns, and what a context's read returns.
_CALLER_ROWS = [('Jupiter',), ('Saturn',)]
_SETTING = ('5s',)


class _Cursor:
    """A cursor recording its statements, tagged with its name, and holding its result.

    Each statement replaces the result, as a client-side cursor's own statement does.
    """

    def __init__(self, name: str, events: list[str], result: list[tuple[Any, ...]]) -> None:
        self.name = name
        self.events = events
        self.result = result
        self._answer = result

    def execute(self, sql: str, params: Any = None) -> None:
        self.events.append(f'{self.name}: {sql}' + ('' if params is None else f' % {params!r}'))
        self.result = self._answer if sql.startswith('SELECT') else []

    def fetchone(self) -> tuple[Any, ...]:
        return self.result[0]

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.result

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *exc: object) -> None:
        self.events.append(f'{self.name}: close')


@contextmanager
def _recorded_atomic(events: list[str]) -> Iterator[None]:
    """Stand in for `transaction.atomic`, recording where the transaction begins and ends."""
    events.append('begin')
    try:
        yield
    except BaseException:
        events.append('rollback')
        raise
    events.append('commit')


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace `transaction.atomic` with `_recorded_atomic`, returning the events list."""
    recorded: list[str] = []
    monkeypatch.setattr(transaction, 'atomic', lambda: _recorded_atomic(recorded))
    return recorded


def _connection(monkeypatch: pytest.MonkeyPatch, events: list[str], *, nested: bool) -> None:
    """Have the default connection report its atomic block and open recorded cursors."""
    db_connection = SimpleNamespace(
        in_atomic_block=nested, cursor=lambda: _Cursor('own', events, [_SETTING])
    )
    monkeypatch.setattr(transaction, 'get_connection', lambda: db_connection)


@pytest.mark.parametrize('nested', [False, True], ids=['alone', 'nested'])
def test__the_callers_cursor_keeps_its_result_after_a_time_limit(
    monkeypatch: pytest.MonkeyPatch, events: list[str], nested: bool
) -> None:
    """The caller fetches its own statement's rows after the context, nested or not."""
    _connection(monkeypatch, events, nested=nested)
    caller = _Cursor('caller', events, _CALLER_ROWS)
    with _POSTGRESQL.time_limit(caller, 500):
        caller.execute('SELECT DISTINCT planet FROM obs_general')
    assert caller.fetchall() == _CALLER_ROWS


def test__a_time_limit_alone_runs_only_its_set_local_on_the_callers_cursor(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    """Outside an atomic block the transaction is the context, and no cursor is opened."""
    _connection(monkeypatch, events, nested=False)
    caller = _Cursor('caller', events, _CALLER_ROWS)
    with _POSTGRESQL.time_limit(caller, 500):
        caller.execute('SELECT 1')
    assert events == [
        'begin',
        'caller: SET LOCAL statement_timeout = 500',
        'caller: SELECT 1',
        'commit',
    ]


def test__a_nested_time_limit_reads_and_sets_back_on_its_own_cursor(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    """Inside an atomic block the context is a savepoint, which would keep a SET LOCAL, so
    the previous value is read and set back, each on a cursor the context closes."""
    _connection(monkeypatch, events, nested=True)
    caller = _Cursor('caller', events, _CALLER_ROWS)
    with _POSTGRESQL.time_limit(caller, 500):
        caller.execute('SELECT 1')
    assert events == [
        'begin',
        "own: SELECT current_setting('statement_timeout')",
        'own: close',
        'caller: SET LOCAL statement_timeout = 500',
        'caller: SELECT 1',
        "own: SELECT set_config('statement_timeout', %s, true) % ['5s']",
        'own: close',
        'commit',
    ]


def test__a_nested_time_limit_leaves_an_error_to_the_savepoint(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    """A rolled-back savepoint takes its SET LOCAL with it, so nothing is set back."""
    _connection(monkeypatch, events, nested=True)
    caller = _Cursor('caller', events, _CALLER_ROWS)
    with pytest.raises(DatabaseError), _POSTGRESQL.time_limit(caller, 500):
        raise DatabaseError('canceling statement due to statement timeout')
    assert events[-2:] == ['caller: SET LOCAL statement_timeout = 500', 'rollback']


def test__a_nested_lock_wait_limit_reads_and_sets_back_on_its_own_cursor(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    """The lock wait's transaction keeps the caller's cursor to its SET LOCAL and its own."""
    _connection(monkeypatch, events, nested=True)
    caller = _Cursor('caller', events, _CALLER_ROWS)
    limit = _POSTGRESQL.lock_wait_limit(caller, 30)
    with limit.transaction():
        caller.execute('SELECT 1')
    assert events == [
        'begin',
        "own: SELECT current_setting('lock_timeout')",
        'own: close',
        'caller: SET LOCAL lock_timeout = 30000',
        'caller: SELECT 1',
        "own: SELECT set_config('lock_timeout', %s, true) % ['5s']",
        'own: close',
        'commit',
    ]
    assert caller.fetchall() == _CALLER_ROWS
