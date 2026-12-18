"""How each brand's result columns are classified, its failures named, and its plans summarized."""

import json
from collections import namedtuple
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import MySQLdb
import psycopg
import pytest
from MySQLdb.constants import FIELD_TYPE

from benchmarks.app_servers import ServerError
from benchmarks.bench_server import GIB, MysqlConfig, MysqlServer
from benchmarks.brand_probe import ColumnClass
from benchmarks.brand_probe._targets import (
    ERROR_CHARACTERS,
    PG_FLOAT4_OID,
    MysqlTarget,
    PostgresTarget,
    pg_plan_summary,
    shorten_error,
)

PgColumn = namedtuple('PgColumn', ['name', 'type_code'])

PLAN = [
    {
        'Plan': {
            'Node Type': 'Hash Join',
            'Join Type': 'Inner',
            'Actual Rows': 4,
            'Actual Loops': 2,
            'Shared Hit Blocks': 10,
            'Shared Read Blocks': 3,
            'Plans': [
                {'Node Type': 'Seq Scan', 'Relation Name': 'obs_general'},
                {
                    'Node Type': 'Hash',
                    'Plans': [
                        {
                            'Node Type': 'Index Scan',
                            'Relation Name': 'obs_pds',
                            'Index Name': 'obs_pds_idx_2',
                        }
                    ],
                },
            ],
        },
        'Planning Time': 0.5,
        'Execution Time': 2.5,
    }
]


def test_mysql_float_and_json_columns_are_classified() -> None:
    """MySQL's FLOAT is single precision; its JSON is parsed; the rest go by value."""
    description = [('a', FIELD_TYPE.FLOAT), ('b', FIELD_TYPE.JSON), ('c', FIELD_TYPE.DOUBLE)]
    assert MysqlTarget.column_classes(description) == [
        ColumnClass.SINGLE,
        ColumnClass.JSON,
        ColumnClass.VALUE,
    ]


def test_postgresql_real_json_and_jsonb_columns_are_classified() -> None:
    """PostgreSQL's real is single precision; json and jsonb are parsed."""
    types = psycopg.postgres.types
    description = [
        PgColumn('a', PG_FLOAT4_OID),
        PgColumn('b', types['json'].oid),
        PgColumn('c', types['jsonb'].oid),
        PgColumn('d', types['float8'].oid),
    ]
    assert PostgresTarget.column_classes(description) == [
        ColumnClass.SINGLE,
        ColumnClass.JSON,
        ColumnClass.JSON,
        ColumnClass.VALUE,
    ]


@pytest.mark.parametrize(
    ('error', 'expected'),
    [
        (MySQLdb.OperationalError(3024, 'maximum statement execution time exceeded'), 'timeout'),
        (MySQLdb.OperationalError(1205, 'Lock wait timeout exceeded'), 'error'),
        (MySQLdb.Error(), 'error'),
    ],
    ids=['execution-time', 'lock-wait', 'no-code'],
)
def test_mysql_names_only_its_execution_time_limit_a_timeout(
    error: BaseException, expected: str
) -> None:
    """A lock wait is an error: only the statement's own limit is a timeout."""
    assert MysqlTarget.failure(error) == expected


@pytest.mark.parametrize(
    ('error', 'expected'),
    [
        (psycopg.errors.QueryCanceled('canceling statement due to statement timeout'), 'timeout'),
        (psycopg.errors.UndefinedTable('relation does not exist'), 'error'),
    ],
    ids=['statement-timeout', 'other'],
)
def test_postgresql_names_a_canceled_statement_a_timeout(
    error: BaseException, expected: str
) -> None:
    """``statement_timeout`` cancels the statement."""
    assert PostgresTarget.failure(error) == expected


def test_an_error_is_shortened() -> None:
    """A long error does not swell the result file."""
    assert shorten_error(ValueError('x' * (ERROR_CHARACTERS + 10))) == 'x' * ERROR_CHARACTERS


def test_a_postgresql_plan_is_summarized() -> None:
    """Node types, indexes, relations, the top node's rows and buffers, and the server's times."""
    summary, _ = pg_plan_summary(PLAN)
    del summary['shape']
    assert summary == {
        'node_types': {'Hash': 1, 'Hash Join': 1, 'Index Scan': 1, 'Seq Scan': 1},
        'indexes': ['obs_pds_idx_2'],
        'relations': ['obs_general', 'obs_pds'],
        'top_rows': 8.0,
        'shared_hit_blocks': 10,
        'shared_read_blocks': 3,
        'planning_ms': 0.5,
        'execution_ms': 2.5,
    }


def test_a_postgresql_plan_s_shape_has_no_numbers() -> None:
    """Index names with digits are written with ``?``, as MySQL's shapes are."""
    _, shape = pg_plan_summary(PLAN)
    assert shape.splitlines() == [
        '-> Hash Join Inner join',
        '  -> Seq Scan on obs_general',
        '  -> Hash',
        '    -> Index Scan on obs_pds using obs_pds_idx_?',
    ]


class _PlanCursor:
    """A cursor that answers EXPLAIN with a plan's JSON text."""

    def __init__(self) -> None:
        """Start with nothing sent."""
        self.sent: list[str] = []

    def execute(self, text: str) -> None:
        """Log the statement."""
        self.sent.append(text)

    def fetchall(self) -> list[tuple[Any]]:
        """Return the plan as JSON text, as a connection returning JSON as text does."""
        return [(json.dumps(PLAN),)]


def test_postgresql_explains_with_analyze_and_buffers() -> None:
    """The plan is executed and its buffers counted, and kept whole beside its summary."""
    cursor = _PlanCursor()
    _, whole = PostgresTarget.explain(cursor, 'SELECT 1')
    assert cursor.sent == ['EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT 1']
    assert whole['explain_json'] == PLAN


class _MysqlConnection:
    """A MySQLdb connection whose ping answers or fails."""

    def __init__(self, *, gone: bool) -> None:
        """Answer the ping unless the server has gone."""
        self.gone = gone

    def ping(self) -> None:
        """Fail as MySQLdb does when the server has gone away."""
        if self.gone:
            raise MySQLdb.OperationalError(2006, 'MySQL server has gone away')


@pytest.mark.parametrize('gone', [False, True])
def test_mysql_finds_a_connection_broken_by_its_ping(gone: bool) -> None:
    """A connection whose server no longer answers is replaced."""
    assert MysqlTarget.broken(_MysqlConnection(gone=gone)) is gone


def test_mysql_cannot_say_whether_a_transaction_is_open() -> None:
    """The session then sends the rollback, which changes nothing when none is open."""
    assert MysqlTarget.transaction_open(object()) is None


@dataclass
class _PgInfo:
    """A psycopg connection's ``info``."""

    transaction_status: psycopg.pq.TransactionStatus


@dataclass
class _PgConnection:
    """The parts of a psycopg connection the target reads."""

    broken: bool = False
    closed: bool = False
    info: _PgInfo = field(default_factory=lambda: _PgInfo(psycopg.pq.TransactionStatus.IDLE))


@pytest.mark.parametrize(
    ('connection', 'expected'),
    [
        (_PgConnection(), False),
        (_PgConnection(broken=True), True),
        (_PgConnection(closed=True), True),
    ],
    ids=['usable', 'broken', 'closed'],
)
def test_postgresql_finds_a_connection_broken_as_psycopg_does(
    connection: _PgConnection, expected: bool
) -> None:
    """psycopg marks a connection whose server went away."""
    assert PostgresTarget.broken(connection) is expected


@pytest.mark.parametrize(
    ('status', 'expected'),
    [
        (psycopg.pq.TransactionStatus.IDLE, False),
        (psycopg.pq.TransactionStatus.INTRANS, True),
        (psycopg.pq.TransactionStatus.INERROR, True),
    ],
    ids=['idle', 'in-transaction', 'in-failed-transaction'],
)
def test_postgresql_says_whether_a_transaction_is_open(
    status: psycopg.pq.TransactionStatus, expected: bool
) -> None:
    """libpq's own status, so no rollback is sent with nothing open."""
    assert PostgresTarget.transaction_open(_PgConnection(info=_PgInfo(status))) is expected


@pytest.mark.parametrize(
    ('error', 'expected'),
    [
        (MySQLdb.OperationalError(1205, 'Lock wait timeout exceeded'), 'OperationalError 1205'),
        (MySQLdb.Error(), 'Error'),
    ],
    ids=['numbered', 'no-number'],
)
def test_a_mysql_failure_is_named_by_class_and_number(error: BaseException, expected: str) -> None:
    """The class says what kind of failure it was, the number which."""
    assert MysqlTarget.error_class(error) == expected


def test_a_postgresql_failure_is_named_by_class_and_sqlstate() -> None:
    """psycopg's class for the SQLSTATE, and the state itself."""
    error = psycopg.errors.UndefinedTable('relation does not exist')
    assert PostgresTarget.error_class(error) == 'UndefinedTable 42P01'


def test_a_mysql_session_holds_the_lock_exclusive(tmp_path: Path) -> None:
    """While it runs no bench_web command, generation switch or other session may start."""
    config = MysqlConfig(
        basedir=tmp_path,
        library_dir=None,
        data_root=tmp_path,
        memory_budget_bytes=GIB,
        io_capacity=1,
    )
    server = MysqlServer(config)
    target = MysqlTarget(server, None, 'bench_x')  # type: ignore[arg-type]  # never consulted
    with (
        target.held(),
        pytest.raises(ServerError, match='a generation switch or a brand_probe session holds'),
        server.web_runs_held(exclusive=False),
    ):
        pass
