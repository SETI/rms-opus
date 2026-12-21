"""How `StatementRunner` sends statements, commits them, and translates their failures.

The runner here is the smallest brand there can be: its driver is a stand-in connection
that records every cursor, statement, fetch, commit and rollback in one list, in the
order they happen, and its one driver error is `_DriverError`. So each test pins what a
brand gets from the base class alone: which statements go out, in what order, and where
the commits and rollbacks fall, inside a transaction and outside one.
"""

from __future__ import annotations

from typing import Any

import pytest

from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.statements import NULL_LOGGER, NullLogger, StatementRunner


class _DriverError(Exception):
    """The stand-in driver's error, which the runner translates."""


class _Cursor:
    """A cursor recording into its connection's event list."""

    def __init__(self, conn: _Connection) -> None:
        self._conn = conn

    def __enter__(self) -> _Cursor:
        self._conn.events.append('open')
        return self

    def __exit__(self, *exc: object) -> None:
        self._conn.events.append('close')

    def execute(self, cmd: str, param_list: Any = None) -> None:
        self._conn.events.append(f'execute {cmd} {param_list}')
        if self._conn.failing is not None and cmd.startswith(self._conn.failing):
            raise _DriverError(f'refused {cmd}')

    def fetchall(self) -> list[tuple[int]]:
        self._conn.events.append('fetchall')
        return [(1,), (2,)]


class _Connection:
    """A connection recording what is done with it, refusing what it is told to."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.failing: str | None = None
        self.commit_fails = False
        self.rollback_fails = False

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def commit(self) -> None:
        self.events.append('commit')
        if self.commit_fails:
            raise _DriverError('commit refused')

    def rollback(self) -> None:
        self.events.append('rollback')
        if self.rollback_fails:
            raise _DriverError('rollback refused')


class _Logger:
    """A logger keeping every message by level."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def log(self, level: str, message: str) -> None:
        self.messages.append((level, message))


class _Runner(StatementRunner):
    """A brand of the stand-in driver: it runs on the cursor and translates `_DriverError`."""

    def __init__(self, logger: Any = None, read_only: bool = False) -> None:
        super().__init__(logger, read_only)
        self.conn = _Connection()

    def _run_statement(self, cur: Any, cmd: str, param_list: Any) -> None:
        cur.execute(cmd, param_list)

    def _translate_error(self, error: Exception) -> ImportDBError | None:
        if isinstance(error, _DriverError):
            return ImportDBError(error)
        return None


def _unit(runner: _Runner, *cmds: str, rollback: bool = False) -> None:
    """Run mutating statements as one unit on one cursor, as a site that reads it does."""
    with runner._statements('Failed to move', rollback=rollback), runner.conn.cursor() as cur:
        for cmd in cmds:
            runner._execute(cmd, cur=cur, mutates=True)


@pytest.fixture
def logger() -> _Logger:
    return _Logger()


@pytest.fixture
def runner(logger: _Logger) -> _Runner:
    return _Runner(logger)


# _run


def test_a_statement_outside_a_transaction_commits_before_its_cursor_closes(
    runner: _Runner,
) -> None:
    """One statement is one unit: run, committed, and its cursor closed, in that order."""
    runner._run('SET a = %s', [1], failure='Failed')

    assert runner.conn.events == ['open', 'execute SET a = %s [1]', 'commit', 'close']


def test_a_statement_inside_a_transaction_does_not_commit(runner: _Runner) -> None:
    """The transaction commits; a statement it holds must not end it early."""
    runner._in_transaction = True

    runner._run('SET a = 1', failure='Failed')

    assert runner.conn.events == ['open', 'execute SET a = 1 None', 'close']


def test_a_statement_told_not_to_commit_does_not_outside_a_transaction(runner: _Runner) -> None:
    """``commit=False`` sends the statement alone, for a session setting."""
    runner._run('SET a = 1', failure='Failed', commit=False)

    assert runner.conn.events == ['open', 'execute SET a = 1 None', 'close']


def test_a_read_only_run_records_a_mutating_statement_without_sending_it() -> None:
    """``mutates`` is what a read-only run refuses; a read is still sent."""
    runner = _Runner(read_only=True)

    runner._run('DELETE FROM t', failure='Failed', mutates=True)
    runner._run('SELECT 1', failure='Failed')

    assert runner._cmds_executed == ['DELETE FROM t', 'SELECT 1']
    assert runner.conn.events == ['open', 'execute SELECT 1 None', 'commit', 'close']


def test_a_failed_statement_is_logged_and_raised_as_the_imports_error(
    runner: _Runner, logger: _Logger
) -> None:
    """The fatal line is the failure's description and the driver's text; nothing commits."""
    runner.conn.failing = 'SET'

    with pytest.raises(ImportDBError, match='refused SET a = 1') as raised:
        runner._run('SET a = 1', failure='Failed to set a')

    assert isinstance(raised.value.__cause__, _DriverError)
    assert logger.messages == [('fatal', 'Failed to set a: refused SET a = 1')]
    assert runner.conn.events == ['open', 'execute SET a = 1 None', 'close']


def test_a_failure_the_caller_handles_is_raised_unlogged(runner: _Runner, logger: _Logger) -> None:
    """``failure=None`` leaves the log to the caller, which reads the error first."""
    runner.conn.failing = 'SET'

    with pytest.raises(ImportDBError):
        runner._run('SET a = 1', failure=None)

    assert logger.messages == []


def test_an_expected_failure_is_raised_unlogged(runner: _Runner, logger: _Logger) -> None:
    """While failures are expected, a failed statement is the caller's to report."""
    runner.conn.failing = 'SET'
    runner._failures_expected = True

    with pytest.raises(ImportDBError):
        runner._run('SET a = 1', failure='Failed to set a')

    assert logger.messages == []


# _statements


def test_a_unit_commits_once_after_its_statements(runner: _Runner) -> None:
    """Several statements on one cursor commit together, after the cursor closes."""
    _unit(runner, 'UPDATE a', 'DELETE b')

    assert runner.conn.events == [
        'open',
        'execute UPDATE a None',
        'execute DELETE b None',
        'close',
        'commit',
    ]


@pytest.mark.parametrize(
    ('in_transaction', 'commit'), [(True, True), (False, False)], ids=['in-transaction', 'told']
)
def test_a_unit_does_not_commit_inside_a_transaction_or_when_told_not_to(
    runner: _Runner, in_transaction: bool, commit: bool
) -> None:
    """The statement runs, and nothing commits it."""
    runner._in_transaction = in_transaction

    with runner._statements('Failed', commit=commit), runner.conn.cursor() as cur:
        runner._execute('UPDATE a', cur=cur)

    assert runner.conn.events == ['open', 'execute UPDATE a None', 'close']


def test_a_failed_unit_told_not_to_commit_still_raises_the_imports_error(
    runner: _Runner, logger: _Logger
) -> None:
    """``commit=False`` changes only what follows a success: a failure is still logged
    and raised, with nothing committed."""
    runner.conn.failing = 'UPDATE'

    with (
        pytest.raises(ImportDBError, match='refused UPDATE a'),
        runner._statements('Failed to update', commit=False),
        runner.conn.cursor() as cur,
    ):
        runner._execute('UPDATE a', cur=cur)

    assert runner.conn.events == ['open', 'execute UPDATE a None', 'close']
    assert logger.messages == [('fatal', 'Failed to update: refused UPDATE a')]


def test_a_failed_unit_that_asks_for_it_is_rolled_back_before_the_error_is_raised(
    runner: _Runner, logger: _Logger
) -> None:
    """``rollback=True`` undoes the statements that ran before the one that failed."""
    runner.conn.failing = 'DELETE'

    with pytest.raises(ImportDBError, match='refused DELETE b'):
        _unit(runner, 'UPDATE a', 'DELETE b', rollback=True)

    assert runner.conn.events == [
        'open',
        'execute UPDATE a None',
        'execute DELETE b None',
        'close',
        'rollback',
    ]
    assert logger.messages == [('fatal', 'Failed to move: refused DELETE b')]


def test_a_failed_unit_is_not_rolled_back_unless_it_asks(runner: _Runner) -> None:
    runner.conn.failing = 'UPDATE'

    with pytest.raises(ImportDBError), runner._statements('Failed'):
        runner._execute('UPDATE a', mutates=True)

    assert 'rollback' not in runner.conn.events


def test_a_failed_unit_inside_a_transaction_leaves_the_rollback_to_it(runner: _Runner) -> None:
    """The transaction rolls back the whole; the unit must not end it early."""
    runner.conn.failing = 'UPDATE'
    runner._in_transaction = True

    with pytest.raises(ImportDBError), runner._statements('Failed', rollback=True):
        runner._execute('UPDATE a', mutates=True)

    assert 'rollback' not in runner.conn.events


def test_a_failed_commit_is_the_units_failure(runner: _Runner, logger: _Logger) -> None:
    """The commit is part of the unit: its failure is logged, translated and rolled back."""
    runner.conn.commit_fails = True

    with pytest.raises(ImportDBError, match='commit refused'):
        _unit(runner, 'UPDATE a', rollback=True)

    assert runner.conn.events[-2:] == ['commit', 'rollback']
    assert logger.messages == [('fatal', 'Failed to move: commit refused')]


def test_a_failed_rollback_replaces_the_units_failure(runner: _Runner, logger: _Logger) -> None:
    """The rollback's error is raised, with the unit's as its context, and neither logged."""
    runner.conn.failing = 'UPDATE'
    runner.conn.rollback_fails = True

    with pytest.raises(ImportDBError, match='rollback refused') as raised:
        _unit(runner, 'UPDATE a', rollback=True)

    assert isinstance(raised.value.__context__, _DriverError)
    assert logger.messages == []


def test_a_failure_that_is_not_the_drivers_is_raised_as_it_is(
    runner: _Runner, logger: _Logger
) -> None:
    """Only the driver's errors are translated and logged; nothing is committed."""
    with pytest.raises(ValueError, match='not a row'), runner._statements('Failed'):
        raise ValueError('not a row')

    assert logger.messages == []
    assert runner.conn.events == []


# _execute_and_fetchall, _commit and _rollback


def test_a_query_reads_its_rows_before_it_commits(runner: _Runner) -> None:
    assert runner._execute_and_fetchall('SELECT a', 'reader') == [(1,), (2,)]

    assert runner.conn.events == ['open', 'execute SELECT a None', 'fetchall', 'close', 'commit']


def test_a_failed_query_names_its_caller(runner: _Runner, logger: _Logger) -> None:
    runner.conn.failing = 'SELECT'

    with pytest.raises(ImportDBError):
        runner._execute_and_fetchall('SELECT a', 'reader')

    assert logger.messages == [('fatal', 'Failed in reader: refused SELECT a')]


def test_a_failed_commit_is_logged_and_translated(runner: _Runner, logger: _Logger) -> None:
    runner.conn.commit_fails = True

    with pytest.raises(ImportDBError, match='commit refused') as raised:
        runner._commit()

    assert isinstance(raised.value.__cause__, _DriverError)
    assert runner.conn.events == ['commit']
    assert logger.messages == [('fatal', 'Failed committing a transaction: commit refused')]


def test_a_failed_rollback_is_translated_and_not_logged(runner: _Runner, logger: _Logger) -> None:
    """The caller reports the transaction's failure; the rollback's is raised for it."""
    runner.conn.rollback_fails = True

    with pytest.raises(ImportDBError, match='rollback refused'):
        runner._rollback()

    assert runner.conn.events == ['rollback']
    assert logger.messages == []


# The null logger


def test_a_runner_given_no_logger_has_the_null_logger() -> None:
    runner = _Runner()

    assert runner.logger is NULL_LOGGER
    assert not runner._has_logger()
    assert _Runner(_Logger())._has_logger()


def test_the_null_logger_discards_what_a_runner_logs() -> None:
    """Statement logging and a failure's fatal line need no logger to go to."""
    runner = _Runner()
    runner.log_sql = True
    runner.conn.failing = 'SET'

    with pytest.raises(ImportDBError):
        runner._run('SET a = 1', failure='Failed')
    NullLogger().log('fatal', 'anything')


def test_a_logged_statement_is_marked_when_a_read_only_run_skips_it(logger: _Logger) -> None:
    runner = _Runner(logger, read_only=True)
    runner.log_sql = True

    runner._run('DELETE FROM t', [1], failure='Failed', mutates=True)

    assert logger.messages == [('debug', '[SIM]  SQL COMMAND: DELETE FROM t PARAMS: [1]')]
