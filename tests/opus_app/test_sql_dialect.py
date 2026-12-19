"""Tests for opus_app.apps.tools.sql_dialect and the PostgreSQL text sql_builder renders.

These need no database server. The MySQL text of every statement is pinned by
test_sql_builder.py, which runs under the MySQL dialect the test settings select; here the
PostgreSQL dialect is put in its place, so the same builder calls render PostgreSQL's text.
The longitude arithmetic is a search risk, so it is checked value for value against
MySQL's, in Python, as well as by its text.
"""

import math
import random
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from django.apps import apps as django_apps
from django.db import DatabaseError, transaction
from django.db.backends.signals import connection_created

from opus_app.apps.tools import apps, sql_builder, sql_dialect
from opus_app.apps.tools.sql_dialect import postgresql as postgresql_dialect

_POSTGRESQL = sql_dialect.for_vendor('postgresql')
_MYSQL = sql_dialect.for_vendor('mysql')

#: The cart's columns and unique key, as the cart writes them.
_CART_COLUMNS = ('session_id', 'obs_general_id', 'opus_id', 'recycled')
_CART_KEY = ('session_id', 'obs_general_id')


@pytest.fixture
def postgresql(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the PostgreSQL dialect the one sql_builder renders through."""
    monkeypatch.setattr(sql_dialect, 'current', lambda: _POSTGRESQL)


class _RecordingCursor:
    """A cursor that records the statements it is given instead of running them.

    A statement with parameters is recorded with them, after ``%``; `fetchone` answers
    with `row`.
    """

    def __init__(self, events: list[str], row: tuple[Any, ...] = ()) -> None:
        self.events = events
        self.row = row

    def execute(self, sql: str, params: Any = None) -> None:
        self.events.append(sql if params is None else f'{sql} % {params!r}')

    def fetchone(self) -> tuple[Any, ...]:
        return self.row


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
def transaction_events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace `transaction.atomic` with `_recorded_atomic`, returning the events list."""
    events: list[str] = []
    monkeypatch.setattr(transaction, 'atomic', lambda: _recorded_atomic(events))
    return events


class _DriverError(Exception):
    """An error as psycopg raises it, carrying its SQLSTATE."""

    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def _error_caused_by(cause: BaseException | None) -> DatabaseError:
    """Return Django's DatabaseError raised from a driver's error, as Django raises it."""
    error = DatabaseError('statement failed')
    error.__cause__ = cause
    return error


# Choosing the dialect


@pytest.mark.parametrize(
    ('vendor', 'dialect_class'),
    [('mysql', sql_dialect.MySQLDialect), ('postgresql', sql_dialect.PostgreSQLDialect)],
)
def test__for_vendor(vendor: str, dialect_class: type[sql_dialect.SQLDialect]) -> None:
    """Each vendor Django names has its brand's dialect."""
    assert isinstance(sql_dialect.for_vendor(vendor), dialect_class)


def test__for_vendor_refuses_another_brand() -> None:
    """A vendor with no dialect is an error, not a guess."""
    with pytest.raises(ValueError, match="No SQL dialect for the database vendor 'sqlite'"):
        sql_dialect.for_vendor('sqlite')


def test__current_follows_the_connection() -> None:
    """The test settings name MySQL, so the current dialect is MySQL's."""
    assert sql_dialect.current() is _MYSQL


# MySQL: what the brand seam adds beyond the text test_sql_builder.py pins


def test__mysql_time_limit_runs_nothing() -> None:
    """On MySQL the SELECT's hint carries the limit, so the context runs no statement."""
    events: list[str] = []
    with _MYSQL.time_limit(_RecordingCursor(events), 500):
        events.append('body')
    assert events == ['body']


@pytest.mark.parametrize(
    ('error', 'expected'),
    [
        (DatabaseError(3024, 'Query execution was interrupted'), True),
        (DatabaseError(1205, 'Lock wait timeout exceeded'), False),
        (DatabaseError(), False),
    ],
    ids=['execution-time-exceeded', 'lock-wait-timeout', 'no-arguments'],
)
def test__mysql_is_time_limit_error(error: DatabaseError, expected: bool) -> None:
    """MySQL's error 3024 is the time limit, read from the exception's first argument."""
    assert _MYSQL.is_time_limit_error(error) is expected


def test__mysql_utc_timestamp() -> None:
    """MySQL's statement time in UTC."""
    assert _MYSQL.utc_timestamp() == 'UTC_TIMESTAMP()'


def test__mysql_lock_wait_limit_sets_and_restores_the_session_wait(
    transaction_events: list[str],
) -> None:
    """The session's wait is read and raised before the transaction, and put back after it."""
    cursor = _RecordingCursor(transaction_events, row=(50,))
    limit = _MYSQL.lock_wait_limit(cursor, 30)
    transaction_events.append('set up')
    with limit.transaction():
        transaction_events.append('body')
    limit.restore()
    assert transaction_events == [
        'SELECT @@SESSION.innodb_lock_wait_timeout',
        'SET SESSION innodb_lock_wait_timeout = %s % [30]',
        'set up',
        'begin',
        'body',
        'commit',
        'SET SESSION innodb_lock_wait_timeout = %s % [50]',
    ]


def test__mysql_lock_wait_limit_rolls_back_an_error_and_restores_the_wait(
    transaction_events: list[str],
) -> None:
    """A statement that fails rolls the transaction back; the wait is restored after it."""
    cursor = _RecordingCursor(transaction_events, row=(50,))
    error = DatabaseError(1205, 'Lock wait timeout exceeded')
    limit = _MYSQL.lock_wait_limit(cursor, 30)
    with pytest.raises(DatabaseError) as raised, limit.transaction():
        raise error
    limit.restore()
    assert raised.value is error
    assert transaction_events[-2:] == [
        'rollback',
        'SET SESSION innodb_lock_wait_timeout = %s % [50]',
    ]


class _FailingCursor(_RecordingCursor):
    """A recording cursor whose statement number `failing` (from 0) raises a DatabaseError."""

    def __init__(self, events: list[str], failing: int, row: tuple[Any, ...] = ()) -> None:
        super().__init__(events, row)
        self.failing = failing
        self.count = 0

    def execute(self, sql: str, params: Any = None) -> None:
        super().execute(sql, params)
        self.count += 1
        if self.count - 1 == self.failing:
            raise DatabaseError(2006, 'MySQL server has gone away')


@pytest.mark.parametrize('failing', [0, 1], ids=['reading-the-wait', 'setting-the-wait'])
def test__mysql_lock_wait_limit_raises_a_failed_set_up(
    transaction_events: list[str], failing: int
) -> None:
    """The wait is read and set before the transaction, and their errors leave the call."""
    cursor = _FailingCursor(transaction_events, failing, row=(50,))
    with pytest.raises(DatabaseError, match='MySQL server has gone away'):
        _MYSQL.lock_wait_limit(cursor, 30)
    assert 'begin' not in transaction_events


def test__mysql_lock_wait_limit_raises_a_failed_restore(transaction_events: list[str]) -> None:
    """The restore's error is the caller's to handle."""
    limit = _MYSQL.lock_wait_limit(_FailingCursor(transaction_events, 2, row=(50,)), 30)
    with pytest.raises(DatabaseError, match='MySQL server has gone away'):
        limit.restore()


@pytest.mark.parametrize(
    ('number', 'recognize'),
    [
        (1205, _MYSQL.is_lock_timeout_error),
        (1213, _MYSQL.is_deadlock_error),
        (1146, _MYSQL.is_missing_table_error),
        (3024, _MYSQL.is_time_limit_error),
    ],
    ids=['lock-wait-timeout', 'deadlock', 'missing-table', 'execution-time-exceeded'],
)
def test__mysql_errors_are_recognized_by_their_numbers(
    number: int, recognize: Callable[[BaseException], bool]
) -> None:
    """Each recognizer accepts its own error number, and no other and no bare error."""
    assert recognize(DatabaseError(number, 'message')) is True
    others = {1205, 1213, 1146, 3024} - {number}
    assert not any(recognize(DatabaseError(other, 'message')) for other in others)
    assert recognize(DatabaseError()) is False


def test__mysql_in_sequence_passes_the_sequence_as_given() -> None:
    """mysqlclient expands the sequence itself, so a tuple stays a tuple."""
    col = sql_builder.column('opus_id', 'obs_files')
    assert sql_builder.in_sequence(col, ('a', 'b')) == sql_builder.Expr(
        '`obs_files`.`opus_id` IN %s', [('a', 'b')]
    )


def test__mysql_prune_statements() -> None:
    """The pruner's orphan-cart delete, chunked delete and size read, as MySQL runs them."""
    assert _MYSQL.delete_joined(
        'cart',
        'cart AS c LEFT JOIN django_session AS s ON s.session_key = c.session_id',
        's.session_key IS NULL',
        alias_sql='c',
    ) == (
        'DELETE c FROM cart AS c '
        'LEFT JOIN django_session AS s ON s.session_key = c.session_id '
        'WHERE s.session_key IS NULL'
    )
    assert _MYSQL.delete_limited('search_results', 'search_id = %s') == (
        'DELETE FROM search_results WHERE search_id = %s LIMIT %s'
    )
    assert _MYSQL.table_size('search_results') == (
        'SELECT DATA_LENGTH, INDEX_LENGTH FROM information_schema.TABLES '
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'search_results'"
    )


@pytest.mark.parametrize('dialect', [_MYSQL, _POSTGRESQL], ids=['mysql', 'postgresql'])
def test__table_size_refuses_a_name_that_is_not_an_identifier(
    dialect: sql_dialect.SQLDialect,
) -> None:
    """The name goes into a string literal, so a quote or anything like it is refused."""
    with pytest.raises(ValueError, match='Unsafe table name'):
        dialect.table_size("search_results' OR '1")


def test__mysql_replace_does_not_name_the_key() -> None:
    """REPLACE finds the key itself, so naming it changes nothing in MySQL's text."""
    assert sql_builder.replace_into_values(
        'cart', _CART_COLUMNS, unique_key=_CART_KEY
    ) == sql_builder.replace_into_values('cart', _CART_COLUMNS)


def test__mysql_replace_select_does_not_name_the_key() -> None:
    """Naming the key changes nothing in MySQL's REPLACE INTO ... SELECT either."""
    select = sql_builder.Select()
    select.add_column(sql_builder.value('sess'))
    select.add_from('obs_general')
    assert sql_builder.replace_into_select(
        'cart', ('session_id',), select, unique_key=('session_id',)
    ) == sql_builder.replace_into_select('cart', ('session_id',), select)


def test__replace_refuses_a_key_it_does_not_write() -> None:
    """A unique key column the statement does not write is a caller's mistake."""
    with pytest.raises(ValueError, match=r"The unique key columns \['obs_general_id'\]"):
        sql_builder.replace_into_values(
            'cart', ('session_id', 'opus_id'), unique_key=('session_id', 'obs_general_id')
        )


# PostgreSQL: identifiers, joins and hints


@pytest.mark.usefixtures('postgresql')
def test__postgresql_quotes_identifiers_in_double_quotes() -> None:
    """Identifiers are validated as on MySQL, then double-quoted."""
    assert sql_builder.column('id', 'obs_general').sql == '"obs_general"."id"'
    with pytest.raises(sql_builder.SQLIdentifierError, match='Unsafe SQL identifier'):
        sql_builder.quote_identifier('obs"general')


@pytest.mark.usefixtures('postgresql')
def test__postgresql_straight_join_is_an_inner_join() -> None:
    """STRAIGHT_JOIN has no PostgreSQL form; the inner join selects the same rows."""
    select = sql_builder.Select()
    select.add_column(sql_builder.column('short_name', 'obs_files'))
    select.add_from('obs_files').append_join(sql_builder.served_observations_join('obs_files'))
    assert select.build() == (
        'SELECT "obs_files"."short_name" FROM "obs_files" INNER JOIN "obs_general" '
        'ON "obs_general"."id"="obs_files"."obs_general_id"',
        [],
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_join_kinds() -> None:
    """INNER and LEFT joins render as they do on MySQL, and an unknown kind is refused."""
    on = sql_builder.columns_equal(sql_builder.column('id', 'a'), sql_builder.column('id', 'b'))
    assert sql_builder.Join('LEFT', 'b', on).render() == (
        ' LEFT JOIN "b" ON "a"."id"="b"."id"',
        [],
    )
    with pytest.raises(ValueError, match="Unsupported join kind: 'CROSS'"):
        sql_builder.Join('CROSS', 'b', on).render()


@pytest.mark.usefixtures('postgresql')
def test__postgresql_drops_the_group_by_index_hint() -> None:
    """IGNORE INDEX FOR GROUP BY has no PostgreSQL form and is dropped."""
    source = sql_builder.AliasedTable(
        'obs_surface_geometry_target', 's', ignore_for_group_by=('PRIMARY',)
    )
    assert source.render() == ('"obs_surface_geometry_target" AS "s"', [])


@pytest.mark.usefixtures('postgresql')
def test__postgresql_select_shape() -> None:
    """DISTINCT, GROUP BY, ORDER BY, LIMIT and OFFSET as rendered, with no time hint."""
    select = sql_builder.Select(distinct=True, max_execution_time=5000)
    select.add_column(sql_builder.column('short_name', 'obs_files'), alias='short')
    select.add_column(sql_builder.count_star(), alias='n')
    select.add_from('obs_files')
    select.add_group_by(sql_builder.column('short'))
    select.add_order_by(sql_builder.column('short'), descending=True)
    select.limit(11)
    select.offset(20)
    assert select.build() == (
        'SELECT DISTINCT "obs_files"."short_name" AS "short",COUNT(*) AS "n"'
        ' FROM "obs_files" GROUP BY "short" ORDER BY "short" DESC NULLS LAST'
        ' LIMIT 11 OFFSET 20',
        [],
    )


@pytest.mark.parametrize(
    ('descending', 'suffix'),
    [(None, ' NULLS FIRST'), (False, ' ASC NULLS FIRST'), (True, ' DESC NULLS LAST')],
    ids=['default', 'ascending', 'descending'],
)
def test__postgresql_places_nulls_as_mysql_does(descending: bool | None, suffix: str) -> None:
    """NULL sorts first ascending and last descending, as on MySQL."""
    assert _POSTGRESQL.order_direction(descending) == suffix


@pytest.mark.parametrize(
    ('descending', 'suffix'),
    [(None, ''), (False, ' ASC'), (True, ' DESC')],
    ids=['default', 'ascending', 'descending'],
)
def test__a_term_that_cannot_be_null_has_no_null_placement(
    descending: bool | None, suffix: str
) -> None:
    """Neither brand places NULL for a term that cannot be NULL; MySQL never does."""
    assert _POSTGRESQL.order_direction(descending, nullable=False) == suffix
    assert _MYSQL.order_direction(descending, nullable=False) == suffix
    assert _MYSQL.order_direction(descending) == suffix


def _page_order(*, nullable: bool) -> str:
    """Return the ORDER BY of a page read by its sort_order, as the current brand writes it."""
    select = sql_builder.Select()
    select.add_column(sql_builder.column('id', 'results'))
    select.add_from('results')
    select.add_order_by(sql_builder.column('sort_order', 'results'), nullable=nullable)
    sql, _params = select.build()
    return sql[sql.index(' ORDER BY ') :]


@pytest.mark.usefixtures('postgresql')
def test__postgresql_orders_a_column_that_cannot_be_null_by_its_index() -> None:
    """A term the caller says cannot be NULL carries no NULLS clause on PostgreSQL."""
    assert _page_order(nullable=False) == ' ORDER BY "results"."sort_order"'
    assert _page_order(nullable=True) == ' ORDER BY "results"."sort_order" NULLS FIRST'


def test__mysql_orders_a_column_that_cannot_be_null_as_it_did() -> None:
    """On MySQL the term is the same whether or not the column can be NULL."""
    assert sql_dialect.current() is _MYSQL
    assert _page_order(nullable=False) == ' ORDER BY `results`.`sort_order`'
    assert _page_order(nullable=True) == ' ORDER BY `results`.`sort_order`'


# PostgreSQL: the time limit


def test__postgresql_time_limit_sets_the_statement_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limit is SET LOCAL statement_timeout, inside a transaction around the context."""
    events: list[str] = []

    @contextmanager
    def atomic() -> Iterator[None]:
        events.append('begin')
        yield
        events.append('end')

    monkeypatch.setattr(transaction, 'atomic', atomic)
    with _POSTGRESQL.time_limit(_RecordingCursor(events), 500):
        events.append('body')
    assert events == ['begin', 'SET LOCAL statement_timeout = 500', 'body', 'end']


#: Limits that are not a positive int, which SET would render literally or read as none.
_BAD_LIMITS = ['1; DROP TABLE obs_general', True, 0, -5, 1.5]
_BAD_LIMIT_IDS = ['text', 'bool', 'zero', 'negative', 'float']


@pytest.mark.parametrize('limit', _BAD_LIMITS, ids=_BAD_LIMIT_IDS)
def test__postgresql_time_limit_must_be_a_positive_int(limit: Any) -> None:
    """SET takes no parameter, so the limit is rendered literally; 0 would be no limit."""
    with (
        pytest.raises(
            ValueError, match='The time limit in milliseconds must be an int of at least 1'
        ),
        _POSTGRESQL.time_limit(_RecordingCursor([]), limit),
    ):
        pass  # pragma: no cover - the context refuses to open


@pytest.mark.parametrize(
    ('cause', 'expected'),
    [(_DriverError('57014'), True), (_DriverError('55P03'), False), (None, False)],
    ids=['query-canceled', 'lock-not-available', 'no-driver-error'],
)
def test__postgresql_is_time_limit_error(cause: BaseException | None, expected: bool) -> None:
    """SQLSTATE 57014, on the driver's error under Django's, is the time limit."""
    assert _POSTGRESQL.is_time_limit_error(_error_caused_by(cause)) is expected


def test__postgresql_utc_timestamp() -> None:
    """The statement's start time to the whole second, as UTC_TIMESTAMP() gives it."""
    assert _POSTGRESQL.utc_timestamp() == "date_trunc('second', statement_timestamp())"


def test__postgresql_time_limit_takes_what_the_setting_holds(
    transaction_events: list[str],
) -> None:
    """statement_timeout holds a 32-bit signed integer of milliseconds, and no more."""
    with _POSTGRESQL.time_limit(_RecordingCursor(transaction_events), 2_147_483_647):
        pass
    assert transaction_events[1] == 'SET LOCAL statement_timeout = 2147483647'
    with (
        pytest.raises(
            ValueError, match='The time limit in milliseconds must be at most 2147483647'
        ),
        _POSTGRESQL.time_limit(_RecordingCursor([]), 2_147_483_648),
    ):
        pass  # pragma: no cover - the context refuses to open


# PostgreSQL: the lock wait limit and the errors


def test__postgresql_lock_wait_limit_sets_the_lock_timeout(
    transaction_events: list[str],
) -> None:
    """The limit is SET LOCAL lock_timeout, in milliseconds, inside the transaction alone:
    nothing runs before it, and nothing is restored after it."""
    limit = _POSTGRESQL.lock_wait_limit(_RecordingCursor(transaction_events), 30)
    transaction_events.append('set up')
    with limit.transaction():
        transaction_events.append('body')
    limit.restore()
    assert transaction_events == [
        'set up',
        'begin',
        'SET LOCAL lock_timeout = 30000',
        'body',
        'commit',
    ]


def test__postgresql_lock_wait_limit_rolls_back_on_an_error(
    transaction_events: list[str],
) -> None:
    """SET LOCAL ends with the transaction, so an error needs nothing restored."""
    limit = _POSTGRESQL.lock_wait_limit(_RecordingCursor(transaction_events), 30)
    with pytest.raises(DatabaseError), limit.transaction():
        raise DatabaseError('canceling statement due to lock timeout')
    limit.restore()
    assert transaction_events == ['begin', 'SET LOCAL lock_timeout = 30000', 'rollback']


@pytest.mark.parametrize('limit', _BAD_LIMITS, ids=_BAD_LIMIT_IDS)
def test__postgresql_lock_wait_limit_must_be_a_positive_int(limit: Any) -> None:
    """SET takes no parameter, so the limit is rendered literally; 0 would be no limit."""
    with pytest.raises(
        ValueError, match='The lock wait limit in seconds must be an int of at least 1'
    ):
        _POSTGRESQL.lock_wait_limit(_RecordingCursor([]), limit)


def test__postgresql_lock_wait_limit_takes_what_the_setting_holds(
    transaction_events: list[str],
) -> None:
    """lock_timeout holds a 32-bit signed integer of milliseconds, so the seconds are at most
    2147483."""
    limit = _POSTGRESQL.lock_wait_limit(_RecordingCursor(transaction_events), 2_147_483)
    with limit.transaction():
        pass
    assert transaction_events[1] == 'SET LOCAL lock_timeout = 2147483000'
    with pytest.raises(ValueError, match='The lock wait limit in seconds must be at most 2147483'):
        _POSTGRESQL.lock_wait_limit(_RecordingCursor([]), 2_147_484)


# The planner's statistics


def test__mysql_refresh_planner_statistics_sends_nothing(transaction_events: list[str]) -> None:
    """InnoDB counts a key's rows from the index, so MySQL is sent no statement."""
    _MYSQL.refresh_planner_statistics(
        _RecordingCursor(transaction_events), 'search_results', 'search_id'
    )
    assert transaction_events == []


def test__postgresql_refresh_planner_statistics_analyzes_the_column(
    transaction_events: list[str],
) -> None:
    """ANALYZE of the one column runs in a transaction that waits briefly for its lock."""
    _POSTGRESQL.refresh_planner_statistics(
        _RecordingCursor(transaction_events), 'search_results', 'search_id'
    )
    assert transaction_events == [
        'begin',
        'SET LOCAL lock_timeout = 200',
        'ANALYZE "search_results" ("search_id")',
        'commit',
    ]


class _AnalyzeFailingCursor(_RecordingCursor):
    """A recording cursor whose ANALYZE raises Django's error from a driver's SQLSTATE."""

    def __init__(self, events: list[str], sqlstate: str) -> None:
        super().__init__(events)
        self.sqlstate = sqlstate

    def execute(self, sql: str, params: Any = None) -> None:
        super().execute(sql, params)
        if sql.startswith('ANALYZE'):
            raise _error_caused_by(_DriverError(self.sqlstate))


@pytest.mark.parametrize(
    ('sqlstate', 'level', 'message'),
    [
        ('55P03', 'DEBUG', 'skipped "search_results" ("search_id"): its lock is held'),
        ('42501', 'ERROR', 'ANALYZE "search_results" ("search_id") failed'),
    ],
    ids=['lock-not-available', 'another-error'],
)
def test__postgresql_refresh_planner_statistics_skips_a_failure(
    transaction_events: list[str],
    caplog: pytest.LogCaptureFixture,
    sqlstate: str,
    level: str,
    message: str,
) -> None:
    """A lock wait that runs out is skipped quietly, another error is logged as one; neither
    leaves the call, and the transaction is rolled back."""
    caplog.set_level('DEBUG', logger='opus_app.apps.tools.sql_dialect.postgresql')
    _POSTGRESQL.refresh_planner_statistics(
        _AnalyzeFailingCursor(transaction_events, sqlstate), 'search_results', 'search_id'
    )
    assert transaction_events[-1] == 'rollback'
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        (level, f'refresh_planner_statistics: {message}')
    ]


@pytest.mark.parametrize(
    ('table', 'column'), [('search_results; DROP', 'search_id'), ('search_results', 'id"')]
)
def test__postgresql_refresh_planner_statistics_refuses_an_unsafe_name(
    table: str, column: str
) -> None:
    """A name is rendered into the statement, so it must be an identifier."""
    with pytest.raises(ValueError, match='Unsafe table name'):
        _POSTGRESQL.refresh_planner_statistics(_RecordingCursor([]), table, column)


# Whether a column leads an index on upper()


class _RecordingConnection:
    """A Django connection whose cursors record their statements and answer with `row`."""

    def __init__(self, alias: str, row: tuple[Any, ...] = (True,)) -> None:
        self.alias = alias
        self.events: list[str] = []
        self.row = row

    @contextmanager
    def cursor(self) -> Iterator[_RecordingCursor]:
        yield _RecordingCursor(self.events, self.row)


@pytest.fixture
def upper_index_answers(monkeypatch: pytest.MonkeyPatch) -> dict[Any, bool]:
    """Give the PostgreSQL dialect an empty cache of upper() index answers for the test."""
    answers: dict[Any, bool] = {}
    monkeypatch.setattr(postgresql_dialect, '_UPPER_INDEX_ANSWERS', answers)
    return answers


def test__mysql_column_leads_upper_index_is_false_and_sends_nothing() -> None:
    """MySQL's statement asks for no such index, so nothing is asked of the server."""
    db_connection = _RecordingConnection('default')
    assert not _MYSQL.column_leads_upper_index(
        db_connection, 'obs_pds', 'bundle_id', nulls_first=False
    )
    assert db_connection.events == []


@pytest.mark.parametrize(('nulls_first', 'option'), [(False, 0), (True, 2)])
@pytest.mark.parametrize('answer', [True, False])
def test__postgresql_column_leads_upper_index_asks_the_catalog(
    upper_index_answers: dict[Any, bool], nulls_first: bool, option: int, answer: bool
) -> None:
    """One catalog statement, its parameters the column, the table, the order's indoption
    and the column twice; its answer is returned."""
    db_connection = _RecordingConnection('default', (answer,))
    assert (
        _POSTGRESQL.column_leads_upper_index(
            db_connection, 'obs_pds', 'note', nulls_first=nulls_first
        )
        is answer
    )
    assert db_connection.events == [
        'SELECT EXISTS (SELECT FROM pg_index AS x'
        ' JOIN pg_class AS i ON i.oid = x.indexrelid'
        ' JOIN pg_am AS am ON am.oid = i.relam'
        ' JOIN pg_opclass AS oc ON oc.oid = x.indclass[0]'
        ' JOIN pg_attribute AS a ON a.attrelid = x.indrelid AND a.attname = %s::name'
        ' WHERE x.indrelid = to_regclass(%s) AND x.indisvalid AND x.indpred IS NULL'
        " AND am.amname = 'btree' AND oc.opcdefault AND x.indcollation[0] = a.attcollation"
        ' AND x.indoption[0] = %s AND pg_get_indexdef(x.indexrelid, 1, true)'
        " IN ('upper(' || quote_ident(%s) || '::text)', 'upper(' || quote_ident(%s) || ')'))"
        f" % ['note', 'obs_pds', {option}, 'note', 'note']"
    ]
    assert upper_index_answers == {('default', 'obs_pds', 'note', nulls_first): answer}


@pytest.mark.parametrize('answer', [True, False])
def test__postgresql_column_leads_upper_index_keeps_its_answer(
    upper_index_answers: dict[Any, bool], answer: bool
) -> None:
    """A second question of the same alias, table, column and order sends nothing, whatever
    the first answer; another alias, table, column or order is asked afresh."""
    first = _RecordingConnection('default', (answer,))
    assert (
        _POSTGRESQL.column_leads_upper_index(first, 'obs_pds', 'note', nulls_first=True) is answer
    )
    again = _RecordingConnection('default', (not answer,))
    assert (
        _POSTGRESQL.column_leads_upper_index(again, 'obs_pds', 'note', nulls_first=True) is answer
    )
    assert again.events == []
    for alias, table, column, nulls_first in [
        ('other', 'obs_pds', 'note', True),
        ('default', 'obs_mission_cassini', 'note', True),
        ('default', 'obs_pds', 'bundle_id', True),
        ('default', 'obs_pds', 'note', False),
    ]:
        fresh = _RecordingConnection(alias, (not answer,))
        assert _POSTGRESQL.column_leads_upper_index(
            fresh, table, column, nulls_first=nulls_first
        ) is (not answer)
        assert len(fresh.events) == 1
    assert len(upper_index_answers) == 5


@pytest.mark.parametrize(('table', 'column'), [('obs_pds;', 'note'), ('obs_pds', 'note-1')])
def test__postgresql_column_leads_upper_index_refuses_an_unsafe_name(
    upper_index_answers: dict[Any, bool], table: str, column: str
) -> None:
    """The names are checked as the other catalog questions check them, before any statement."""
    db_connection = _RecordingConnection('default')
    with pytest.raises(ValueError, match='Unsafe table name'):
        _POSTGRESQL.column_leads_upper_index(db_connection, table, column, nulls_first=False)
    assert db_connection.events == []
    assert upper_index_answers == {}


@pytest.mark.parametrize(
    ('sqlstate', 'recognize'),
    [
        ('55P03', _POSTGRESQL.is_lock_timeout_error),
        ('40P01', _POSTGRESQL.is_deadlock_error),
        ('42P01', _POSTGRESQL.is_missing_table_error),
        ('57014', _POSTGRESQL.is_time_limit_error),
    ],
    ids=['lock-not-available', 'deadlock-detected', 'undefined-table', 'query-canceled'],
)
def test__postgresql_errors_are_recognized_by_their_sqlstates(
    sqlstate: str, recognize: Callable[[BaseException], bool]
) -> None:
    """Each recognizer accepts its own SQLSTATE on the driver's error, and no other."""
    assert recognize(_error_caused_by(_DriverError(sqlstate))) is True
    others = {'55P03', '40P01', '42P01', '57014'} - {sqlstate}
    assert not any(recognize(_error_caused_by(_DriverError(other))) for other in others)
    assert recognize(_error_caused_by(None)) is False
    # MySQL's error number in the arguments means nothing on PostgreSQL.
    assert recognize(DatabaseError(1205, 'Lock wait timeout exceeded')) is False


def test__postgresql_prune_statements() -> None:
    """The pruner's statements select by row id, and read the size from the size functions."""
    assert _POSTGRESQL.delete_joined(
        'cart',
        'cart AS c LEFT JOIN django_session AS s ON s.session_key = c.session_id',
        's.session_key IS NULL',
        alias_sql='c',
    ) == (
        'DELETE FROM cart WHERE cart.ctid IN (SELECT c.ctid FROM cart AS c '
        'LEFT JOIN django_session AS s ON s.session_key = c.session_id '
        'WHERE s.session_key IS NULL)'
    )
    assert _POSTGRESQL.delete_limited('search_results', 'search_id = %s') == (
        'DELETE FROM search_results WHERE ctid IN'
        ' (SELECT ctid FROM search_results WHERE search_id = %s LIMIT %s)'
    )
    assert _POSTGRESQL.table_size('search_results') == (
        "SELECT pg_table_size('search_results'), pg_indexes_size('search_results')"
    )


# PostgreSQL: expressions


@pytest.mark.usefixtures('postgresql')
def test__postgresql_comparisons_and_lists() -> None:
    """Comparisons, IN lists and BETWEEN render as on MySQL, with their parameters."""
    col = sql_builder.column('planet_id', 'obs_general')
    assert sql_builder.binary_op(col, '>=', sql_builder.value(3)) == sql_builder.Expr(
        '"obs_general"."planet_id" >= %s', [3]
    )
    assert sql_builder.in_values(col, [3, 5]) == sql_builder.Expr(
        '"obs_general"."planet_id" IN (%s,%s)', [3, 5]
    )
    assert sql_builder.sort_order_range('results', 200, 100) == sql_builder.Expr(
        '"results"."sort_order" BETWEEN %s AND %s', [201, 300]
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_json_first_element_is_an_integer() -> None:
    """The first element of a jsonb list, cast so it compares with mult.id as a number."""
    expr = sql_builder.json_extract_first(sql_builder.column('target_name', 'obs_general'))
    assert expr == sql_builder.Expr('("obs_general"."target_name"->>0)::integer', [])


@pytest.mark.usefixtures('postgresql')
def test__postgresql_json_first_element_in_the_mult_join() -> None:
    """A MULTIGROUP column joins mult on its first id, compared as an integer."""
    join = sql_builder.mult_join(
        'mult_obs_general_target_name',
        7,
        sql_builder.json_extract_first(sql_builder.column('target_name', 'obs_general')),
    )
    assert join.render() == (
        ' LEFT JOIN "mult" AS "mult_obs_general_target_name"'
        ' ON "mult_obs_general_target_name"."field_id" = %s'
        ' AND "mult_obs_general_target_name"."id"=("obs_general"."target_name"->>0)::integer',
        [7],
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_angular_separation_text() -> None:
    """MySQL's MOD written out in double precision, its operand bound twice."""
    expr = sql_builder.angular_separation(
        sql_builder.column('j2000_longitude', 'obs_ring_geometry'), 30.0
    )
    shifted = '(CAST(%s AS double precision) - "obs_ring_geometry"."j2000_longitude" + 540)'
    assert expr == sql_builder.Expr(
        f'ABS({shifted} - 360 * FLOOR({shifted} / 360) - 180)', [30.0, 30.0]
    )


def test__postgresql_angular_separation_binds_the_columns_parameters_with_each_operand() -> None:
    """Each copy of the shifted operand carries the target and then the column's own."""
    sql, params = _POSTGRESQL.angular_separation(('(c + %s)', [7]), 30.0)
    shifted = '(CAST(%s AS double precision) - (c + %s) + 540)'
    assert sql == f'ABS({shifted} - 360 * FLOOR({shifted} / 360) - 180)'
    assert params == [30.0, 7, 30.0, 7]


def test__mysql_angular_separation_binds_the_columns_parameters_after_the_target() -> None:
    """MySQL's expression names the target once, before the column."""
    assert _MYSQL.angular_separation(('(c + %s)', [7]), 30.0) == (
        'ABS(MOD(%s - (c + %s) + 540., 360.) - 180.)',
        [30.0, 7],
    )


# A column that is not text, compared through its text


def test__text_form() -> None:
    """MySQL converts the column itself; PostgreSQL casts it to text under "C"."""
    assert _MYSQL.text_form('`t`.`c`') == '`t`.`c`'
    assert _POSTGRESQL.text_form('"t"."c"') == 'CAST("t"."c" AS text) COLLATE "C"'


# The numbers a dialect renders literally


@pytest.mark.parametrize(
    'milliseconds',
    ['1; DROP TABLE obs_general', True, -1, 1.5],
    ids=['text', 'bool', 'negative', 'float'],
)
def test__mysql_execution_time_hint_must_be_an_int_of_at_least_zero(milliseconds: Any) -> None:
    """The hint is rendered into a comment; 0 is MySQL's no limit."""
    with pytest.raises(
        ValueError, match='The time limit in milliseconds must be an int of at least 0'
    ):
        _MYSQL.execution_time_hint(milliseconds)


def test__mysql_execution_time_hint_takes_zero() -> None:
    """0 renders, as MySQL reads it: no limit."""
    assert _MYSQL.execution_time_hint(0) == '/*+ MAX_EXECUTION_TIME(0) */ '


@pytest.mark.parametrize('dialect', [_MYSQL, _POSTGRESQL], ids=['mysql', 'postgresql'])
@pytest.mark.parametrize('limit', [True, -1], ids=['bool', 'negative'])
def test__distinct_values_refuses_a_row_limit_it_cannot_render(
    dialect: sql_dialect.SQLDialect, limit: Any
) -> None:
    """The dialect renders LIMIT literally, so it checks the number itself."""
    with pytest.raises(ValueError, match='The row limit must be an int of at least 0'):
        dialect.distinct_values(
            ('t', 'c'),
            ('t', []),
            None,
            None,
            joined=False,
            prefix=False,
            limit=limit,
            max_execution_time=500,
            text=False,
            declared_text=False,
            nullable=False,
        )


# The tools app


def test__the_tools_app_connects_its_preparation_to_each_new_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ready() connects prepare_connection to Django's connection_created signal."""
    connected: list[Any] = []
    monkeypatch.setattr(
        connection_created, 'connect', lambda receiver, **kwargs: connected.append(receiver)
    )
    django_apps.get_app_config('tools').ready()
    assert connected == [apps.prepare_connection]


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize('operator', ['LIKE', 'NOT LIKE', 'RLIKE'])
def test__postgresql_text_operators_are_not_rendered(operator: str) -> None:
    """Pattern comparisons depend on how text compares, so PostgreSQL refuses them."""
    with pytest.raises(
        NotImplementedError, match=f'The PostgreSQL dialect does not render {operator}$'
    ):
        sql_builder.binary_op(
            sql_builder.column('opus_id', 'obs_general'), operator, sql_builder.value('co%')
        )


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize(
    'values', [('a', 'b'), ['a', 'b'], ()], ids=['tuple', 'list', 'empty-tuple']
)
def test__postgresql_in_sequence_binds_a_list_to_any(values: tuple[str, ...] | list[str]) -> None:
    """psycopg 3 binds a list, never a tuple, as an array, and ANY matches its elements."""
    expr = sql_builder.in_sequence(sql_builder.column('opus_id', 'obs_files'), values)
    assert expr == sql_builder.Expr('"obs_files"."opus_id" = ANY(%s)', [list(values)])
    assert type(expr.params[0]) is list


@pytest.mark.usefixtures('postgresql')
def test__postgresql_in_sequence_keeps_the_parameter_in_place() -> None:
    """The sequence is the one parameter after the expression's own, as on MySQL."""
    expr = sql_builder.in_sequence(sql_builder.value('x'), ('a', 'b'))
    assert expr == sql_builder.Expr('%s = ANY(%s)', ['x', ['a', 'b']])


@pytest.mark.usefixtures('postgresql')
def test__postgresql_ascii_comparable_folds_as_mysql() -> None:
    """A PostgreSQL ASCII column holds MySQL's ASCII text, so the caller's folds the same."""
    assert sql_builder.ascii_comparable('Müller ①') == 'Muller 1'
    assert sql_builder.ascii_comparable('ﬁ①', compatibility=False) == '\x7f\x7f'


# PostgreSQL: statements


@pytest.mark.usefixtures('postgresql')
def test__postgresql_insert_into_select_with_row_number() -> None:
    """A search build's statement: INSERT ... SELECT with ROW_NUMBER() OVER."""
    select = sql_builder.Select()
    select.add_column(sql_builder.value(12))
    select.add_column(
        sql_builder.row_number(
            [
                (sql_builder.column('time1', 'obs_general'), True),
                (sql_builder.column('opus_id', 'obs_general'), None),
            ]
        )
    )
    select.add_column(sql_builder.column('id', 'obs_general'))
    select.add_from('obs_general')
    assert sql_builder.insert_into_select(
        'search_results', ('search_id', 'sort_order', 'obs_general_id'), select
    ) == (
        'INSERT INTO "search_results" ("search_id","sort_order","obs_general_id")'
        ' SELECT %s,ROW_NUMBER() OVER (ORDER BY "obs_general"."time1" DESC NULLS LAST,'
        '"obs_general"."opus_id" NULLS FIRST),"obs_general"."id" FROM "obs_general"',
        [12],
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_row_number_without_an_order() -> None:
    """ROW_NUMBER() OVER () is portable as it stands."""
    assert sql_builder.row_number([]) == sql_builder.Expr('ROW_NUMBER() OVER ()', [])


@pytest.mark.usefixtures('postgresql')
def test__postgresql_delete_from_and_update() -> None:
    """The single-table DELETE and UPDATE render as on MySQL, in double quotes."""
    where = sql_builder.binary_op(
        sql_builder.column('session_id', 'cart'), '=', sql_builder.value('sess')
    )
    assert sql_builder.delete_from('cart', where) == (
        'DELETE FROM "cart" WHERE "cart"."session_id" = %s',
        ['sess'],
    )
    assert sql_builder.update('cart', [('recycled', 0)], where) == (
        'UPDATE "cart" SET "recycled"=%s WHERE "cart"."session_id" = %s',
        [0, 'sess'],
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_delete_joined_deletes_through_a_subquery() -> None:
    """The rows MySQL's multi-table DELETE removes, selected by their row ids."""
    from_source = sql_builder.FromSource('cart')
    from_source.add_join(
        'INNER',
        sql_builder.search_results_source(12),
        sql_builder.columns_equal(
            sql_builder.column('id', sql_builder.SEARCH_RESULTS_ALIAS),
            sql_builder.column('obs_general_id', 'cart'),
        ),
    )
    where = sql_builder.join_exprs(
        [
            sql_builder.binary_op(
                sql_builder.column('session_id', 'cart'), '=', sql_builder.value('sess')
            ),
            sql_builder.sort_order_range(sql_builder.SEARCH_RESULTS_ALIAS, 0, 10),
        ],
        'AND',
    )
    assert sql_builder.delete_joined('cart', from_source, where) == (
        'DELETE FROM "cart" WHERE "cart".ctid IN (SELECT "cart".ctid FROM "cart" INNER JOIN'
        ' (SELECT "search_results"."obs_general_id" AS "id","search_results"."sort_order"'
        ' FROM "search_results" WHERE "search_results"."search_id" = %s) AS "results"'
        ' ON "results"."id"="cart"."obs_general_id"'
        ' WHERE "cart"."session_id" = %s AND "results"."sort_order" BETWEEN %s AND %s)',
        [12, 'sess', 1, 10],
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_replace_into_values_is_an_upsert() -> None:
    """REPLACE INTO ... VALUES is INSERT ... ON CONFLICT on the cart's unique key."""
    assert sql_builder.replace_into_values('cart', _CART_COLUMNS, unique_key=_CART_KEY) == (
        'INSERT INTO "cart" ("session_id","obs_general_id","opus_id","recycled")'
        ' VALUES (%s,%s,%s,%s) ON CONFLICT ("session_id","obs_general_id")'
        ' DO UPDATE SET "opus_id"=EXCLUDED."opus_id","recycled"=EXCLUDED."recycled"'
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_replace_into_select_is_an_upsert() -> None:
    """REPLACE INTO ... SELECT is INSERT ... SELECT ... ON CONFLICT, the parameters unmoved."""
    select = sql_builder.Select()
    select.add_column(sql_builder.value('sess'))
    select.add_column(sql_builder.column('id', 'obs_general'))
    select.add_column(sql_builder.column('opus_id', 'obs_general'))
    select.add_column(sql_builder.value(0))
    select.add_from('obs_general')
    assert sql_builder.replace_into_select('cart', _CART_COLUMNS, select, unique_key=_CART_KEY) == (
        'INSERT INTO "cart" ("session_id","obs_general_id","opus_id","recycled")'
        ' SELECT %s,"obs_general"."id","obs_general"."opus_id",%s FROM "obs_general"'
        ' ON CONFLICT ("session_id","obs_general_id")'
        ' DO UPDATE SET "opus_id"=EXCLUDED."opus_id","recycled"=EXCLUDED."recycled"',
        ['sess', 0],
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_replace_of_key_columns_alone_does_nothing_on_conflict() -> None:
    """With nothing outside the key to replace, the existing row is left as it is."""
    assert sql_builder.replace_into_values('cart', _CART_KEY, unique_key=_CART_KEY) == (
        'INSERT INTO "cart" ("session_id","obs_general_id") VALUES (%s,%s)'
        ' ON CONFLICT ("session_id","obs_general_id") DO NOTHING'
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_replace_needs_the_unique_key() -> None:
    """PostgreSQL names the key it conflicts on, so a write that names none is refused."""
    with pytest.raises(ValueError, match='needs the unique key they replace on'):
        sql_builder.replace_into_values('cart', _CART_COLUMNS)


# The longitude arithmetic, value for value
#
# A longitude search compares angular_separation(column, target) with a bound, so the two
# brands select the same rows only if they compute the same double for every pair. The
# target is the view's `% 360.0` of the user's center, in [0, 360]; the column is a
# longitude center, which its schema bounds to [0, 360]. So MOD's operand,
# target - column + 540, lies in [180, 900]. Each brand's rendered text is evaluated in
# Python's IEEE doubles: MySQL computes MOD of a DOUBLE with the C library's fmod, which
# is math.fmod, and PostgreSQL's FLOOR of double precision is math.floor.

_LONGITUDE_RANGE = (0.0, 360.0)


def _evaluator(dialect: sql_dialect.SQLDialect) -> Any:
    """Return a function of (target, column) that evaluates a dialect's rendered text."""
    sql, params = dialect.angular_separation(('c', []), 0.0)
    assert params == [0.0] * len(params)
    python = (
        sql.replace('CAST(%s AS double precision)', 't')
        .replace('%s', 't')
        .replace('ABS', 'abs')
        .replace('MOD', 'math.fmod')
        .replace('FLOOR', 'math.floor')
    )
    code = compile(python, f'<{dialect.vendor} angular_separation>', 'eval')
    return lambda t, c: eval(code, {'math': math, 'abs': abs}, {'t': t, 'c': c})


def _neighbors(value: float, steps: int) -> list[float]:
    """Return a value and the doubles up to `steps` apart from it, within the range."""
    low, high = _LONGITUDE_RANGE
    found = [value]
    below = above = value
    for _ in range(steps):
        below = math.nextafter(below, -math.inf)
        above = math.nextafter(above, math.inf)
        found += [below, above]
    return [v for v in found if low <= v <= high]


def _longitude_pairs() -> list[tuple[float, float]]:
    """Return (target, column) pairs: random ones, and ones where MOD's operand wraps."""
    rng = random.Random(20261217)
    low, high = _LONGITUDE_RANGE
    pairs = [(rng.uniform(low, high), rng.uniform(low, high)) for _ in range(100_000)]
    # Typed values, with a few decimals, as a user enters them.
    pairs += [
        (round(rng.uniform(low, high), 3), round(rng.uniform(low, high), 3)) for _ in range(50_000)
    ]
    specials = [0.0, 5e-324, 1e-9, 90.0, 179.999, 180.0, 270.0, 359.999, 360.0]
    pairs += [(t, c) for t in specials for c in specials]
    # target - column = -180 or 180 puts the operand on 360 or 720, where MOD wraps;
    # every double nearby is tried.
    for target in [*specials, *(rng.uniform(low, high) for _ in range(1_000))]:
        for offset in (-180.0, 180.0):
            for col in _neighbors(target - offset, 8):
                pairs += [(t, col) for t in _neighbors(target, 2)]
    return pairs


def test__fmod_identity_over_the_operands_range() -> None:
    """x - 360 * floor(x / 360) is fmod(x, 360) for every x in [180, 900] tried."""
    rng = random.Random(20261217)
    operands = [rng.uniform(180.0, 900.0) for _ in range(100_000)]
    for multiple in (180.0, 360.0, 540.0, 720.0, 900.0):
        value = below = above = multiple
        operands.append(value)
        for _ in range(2_000):
            below = math.nextafter(below, -math.inf)
            above = math.nextafter(above, math.inf)
            operands += [below, above]
    mismatches = [
        x
        for x in operands
        if 180.0 <= x <= 900.0 and x - 360 * math.floor(x / 360) != math.fmod(x, 360.0)
    ]
    assert mismatches == []


def test__angular_separation_agrees_with_mysql_value_for_value() -> None:
    """PostgreSQL's expression gives MySQL's double for every longitude pair tried."""
    mysql = _evaluator(_MYSQL)
    postgresql = _evaluator(_POSTGRESQL)
    values = [(t, c, mysql(t, c), postgresql(t, c)) for t, c in _longitude_pairs()]
    assert [value for value in values if value[2] != value[3]] == []


def test__angular_separation_is_the_distance_between_the_longitudes() -> None:
    """Both brands give the shorter way round the circle, in [0, 180]."""
    postgresql = _evaluator(_POSTGRESQL)
    assert postgresql(350.0, 10.0) == pytest.approx(20.0)
    assert postgresql(10.0, 350.0) == pytest.approx(20.0)
    assert postgresql(0.0, 180.0) == pytest.approx(180.0)
    assert postgresql(360.0, 0.0) == pytest.approx(0.0)
