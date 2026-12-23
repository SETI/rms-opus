"""The server a session runs on: how it connects, restarts cold, reads types, and plans.

Each target also reads its server's memory scope back (``memory_scope``) and names the
figure of its cold start that says whether the start was cold (``COLD_FIGURE``), which a
session checks against the limit ``scenarios/brand_probe.toml`` gives.
"""

from __future__ import annotations

import contextlib
import importlib.metadata
import json
from collections import Counter
from typing import TYPE_CHECKING, Any

import MySQLdb
import psycopg
from MySQLdb.constants import FIELD_TYPE
from psycopg.types.string import TextLoader

from benchmarks import bench_server, pg_server, query_capture
from benchmarks.brand_probe._canonical import ColumnClass
from benchmarks.brand_probe._script import MYSQL, MYSQL_DIALECT, POSTGRESQL, POSTGRESQL_DIALECT

if TYPE_CHECKING:
    from collections.abc import Sequence

    from benchmarks.bench_server import MysqlServer
    from benchmarks.brand_probe._script import Dialect
    from benchmarks.memory_scope import ScopeMemory
    from benchmarks.pg_server import PostgresServer

#: MySQL's error when ``MAX_EXECUTION_TIME`` stopped a statement (``ER_QUERY_TIMEOUT``).
MYSQL_QUERY_TIMEOUT = 3024

#: PostgreSQL's single-precision and JSON types, by object id.
PG_FLOAT4_OID = psycopg.postgres.types['float4'].oid
PG_JSON_OIDS = frozenset({psycopg.postgres.types['json'].oid, psycopg.postgres.types['jsonb'].oid})

#: How many characters of a failed statement's error a result keeps.
ERROR_CHARACTERS = 500


def register_json_as_text(connection: psycopg.Connection[Any]) -> None:
    """Have a PostgreSQL connection return ``json`` and ``jsonb`` values as their text.

    MySQLdb returns MySQL's ``JSON`` as text, so with this both drivers hand the same
    kind of value to the canonical form, which parses both alike
    (`benchmarks.brand_probe._canonical`), and neither parses inside the clock.

    Parameters:
        connection: The connection.
    """
    for name in ('json', 'jsonb'):
        connection.adapters.register_loader(name, TextLoader)


def shorten_error(error: BaseException) -> str:
    """Return a failed statement's error, cut to `ERROR_CHARACTERS` characters.

    Parameters:
        error: The driver's exception.

    Returns:
        Its text.
    """
    return str(error)[:ERROR_CHARACTERS]


class MysqlTarget:
    """A session's server when it runs on the harness-owned MySQL server.

    Attributes:
        brand: `benchmarks.brand_probe._script.MYSQL`.
        dialect: Its statement texts.
        errors: The exceptions a failed statement raises.
        COLD_FIGURE: The entry of `cold_start` a cold start must keep low: the buffer
            pool's data pages once the restarted server answers.
    """

    brand = MYSQL
    dialect: Dialect = MYSQL_DIALECT
    errors: tuple[type[BaseException], ...] = (MySQLdb.Error,)
    COLD_FIGURE = 'buffer_pool_pages_data'

    def __init__(self, server: MysqlServer, other: PostgresServer, schema: str) -> None:
        """Describe the target; nothing is connected.

        Parameters:
            server: The owned MySQL server, started in its memory scope by `cold_start`.
            other: The owned PostgreSQL server, which must not run during a timed session.
            schema: The schema holding the rows, every connection's default.
        """
        self.server = server
        self.other = other
        self.schema = schema

    def connect(self) -> Any:
        """Open a connection in autocommit mode with the schema as its default.

        Returns:
            A MySQLdb connection.
        """
        return self.server.connect(self.schema)

    def is_running(self) -> bool:
        """Return whether the server answers."""
        return self.server.is_running()

    def other_running(self) -> bool:
        """Return whether the owned PostgreSQL server runs, by its pid file alone."""
        return self.other.pid() is not None

    def held(self) -> contextlib.AbstractContextManager[None]:
        """Hold the server's web-runs lock exclusive, as a generation switch does.

        The session restarts the server, so no ``bench_web`` command, generation switch
        or other session may use it meanwhile.

        Returns:
            The lock's context.
        """
        return self.server.web_runs_held(exclusive=True)

    def memory_scope(self) -> ScopeMemory:
        """Read the server's memory scope, checked against its budget.

        Returns:
            The scope's accounting.

        Raises:
            ServerError: As `benchmarks.bench_server.MysqlServer.held_to_budget` raises.
        """
        return self.server.held_to_budget()

    def cold_start(self) -> dict[str, Any]:
        """Restart the server, which with ``O_DIRECT`` and no buffer pool dump starts cold.

        Returns:
            The buffer pool's data pages once it answers again, which a cold start leaves
            at what the server's own start-up reads.
        """
        self.server.restart()
        with contextlib.closing(self.server.connect()) as connection:
            status = bench_server.global_status(connection)
        return {
            'restart': 'mysqld',
            self.COLD_FIGURE: status['Innodb_buffer_pool_pages_data'],
        }

    def environment(self) -> dict[str, Any]:
        """Return the server's entries for a result's environment.

        Returns:
            What `benchmarks.bench_server.server_environment` records.

        Raises:
            ServerError: If the server's buffer pool is not the one its cold starts
                (`cold_start`) give it, so the pool recorded would not be the one timed
                (`benchmarks.bench_server.require_sized_pool`).
        """
        bench_server.require_sized_pool(self.server)
        return bench_server.server_environment(self.server)

    @staticmethod
    def driver() -> dict[str, str]:
        """Return the driver's name and versions.

        Returns:
            The ``mysqlclient`` distribution's version and the client library's.
        """
        return {
            'name': 'mysqlclient',
            'version': importlib.metadata.version('mysqlclient'),
            'client_library': str(MySQLdb._mysql.get_client_info()),  # type: ignore[no-untyped-call]  # MySQLdb ships no annotations
        }

    @staticmethod
    def column_classes(description: Sequence[Sequence[Any]]) -> list[ColumnClass]:
        """Classify a result's columns by their MySQL field types.

        Parameters:
            description: The cursor's description.

        Returns:
            `ColumnClass.SINGLE` for ``FLOAT``, `ColumnClass.JSON` for ``JSON``, and
            `ColumnClass.VALUE` for every other column.
        """
        classes = {FIELD_TYPE.FLOAT: ColumnClass.SINGLE, FIELD_TYPE.JSON: ColumnClass.JSON}
        return [classes.get(column[1], ColumnClass.VALUE) for column in description]

    @staticmethod
    def failure(error: BaseException) -> str:
        """Say how a statement failed.

        Parameters:
            error: The driver's exception.

        Returns:
            ``timeout`` when ``MAX_EXECUTION_TIME`` stopped it, else ``error``.
        """
        code = error.args[0] if len(error.args) > 0 else None
        return 'timeout' if code == MYSQL_QUERY_TIMEOUT else 'error'

    @staticmethod
    def error_class(error: BaseException) -> str:
        """Name the kind of a statement's failure.

        Parameters:
            error: The driver's exception.

        Returns:
            Its class's name, and MySQL's error number where it carries one.
        """
        code = error.args[0] if len(error.args) > 0 else None
        name = type(error).__name__
        return f'{name} {code}' if isinstance(code, int) else name

    @staticmethod
    def broken(connection: Any) -> bool:
        """Say whether a failure left a connection unusable.

        Parameters:
            connection: A MySQLdb connection.

        Returns:
            Whether the server no longer answers it (``ping`` fails).
        """
        try:
            connection.ping()
        except MySQLdb.Error:
            return True
        return False

    @staticmethod
    def transaction_open(connection: Any) -> bool | None:
        """Say whether a connection has a transaction open.

        Parameters:
            connection: A MySQLdb connection.

        Returns:
            None: the driver cannot say without a statement, and a ``ROLLBACK`` with no
            transaction open changes nothing on MySQL, so the session sends it regardless.
        """
        return None

    @staticmethod
    def explain(cursor: Any, text: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Record a statement's plan as the harness's replay does.

        The statement runs once under ``EXPLAIN ANALYZE``, and is planned once with
        ``EXPLAIN FORMAT=JSON``.

        Parameters:
            cursor: A cursor on a connection set up for the block.
            text: The statement.

        Returns:
            The summary (the plan's shape and its name, each table's access type, the
            top iterator's rows, the rows examined per table and in all) and the plans
            whole.
        """
        cursor.execute(f'EXPLAIN ANALYZE {text}')
        analyzed = str(cursor.fetchall()[0][0])
        cursor.execute(f'EXPLAIN FORMAT=JSON {text}')
        plan_json = str(cursor.fetchall()[0][0])
        shape = query_capture.plan_shape(analyzed)
        rows = query_capture.summarize_analyze(analyzed)
        summary = {
            'shape': query_capture.shape_id(shape),
            'access_types': query_capture.access_types(plan_json),
            'top_rows': rows['top_rows'],
            'rows_examined': rows['rows_examined'],
            'table_rows': rows['tables'],
        }
        return summary, {
            'shape_tree': shape,
            'explain_analyze': analyzed,
            'explain_json': plan_json,
        }


def pg_plan_summary(document: Any) -> tuple[dict[str, Any], str]:
    """Summarize ``EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`` output.

    Parameters:
        document: The parsed output: a list holding one object with ``Plan``.

    Returns:
        The summary and the plan's shape. The shape has one line per node, indented by
        depth, with its node type, join type, relation and index, every number written
        as ``?`` (`benchmarks.query_capture.normalize_numbers`). The summary holds the
        shape's name, each node type and how many nodes have it, the indexes and
        relations named, the top node's rows and its shared buffers hit and read (which
        count its children's), and the planning and execution times the server measured,
        which are recorded but never compared.
    """
    top = document[0]
    lines: list[str] = []
    node_types: Counter[str] = Counter()
    indexes: set[str] = set()
    relations: set[str] = set()

    def walk(node: dict[str, Any], depth: int) -> None:
        """Visit a node and its children in order."""
        node_types[str(node['Node Type'])] += 1
        parts = [str(node['Node Type'])]
        if 'Join Type' in node:
            parts.append(f'{node["Join Type"]} join')
        if 'Relation Name' in node:
            relations.add(str(node['Relation Name']))
            parts.append(f'on {node["Relation Name"]}')
        if 'Index Name' in node:
            indexes.add(str(node['Index Name']))
            parts.append(f'using {node["Index Name"]}')
        lines.append('  ' * depth + '-> ' + query_capture.normalize_numbers(' '.join(parts)))
        for child in node.get('Plans', []):
            walk(child, depth + 1)

    plan = top['Plan']
    walk(plan, 0)
    shape = '\n'.join(lines)
    summary = {
        'shape': query_capture.shape_id(shape),
        'node_types': dict(sorted(node_types.items())),
        'indexes': sorted(indexes),
        'relations': sorted(relations),
        'top_rows': float(plan.get('Actual Rows', 0)) * float(plan.get('Actual Loops', 1)),
        'shared_hit_blocks': int(plan.get('Shared Hit Blocks', 0)),
        'shared_read_blocks': int(plan.get('Shared Read Blocks', 0)),
        'planning_ms': top.get('Planning Time'),
        'execution_ms': top.get('Execution Time'),
    }
    return summary, shape


class PostgresTarget:
    """A session's server when it runs on the harness-owned PostgreSQL server.

    Attributes:
        brand: `benchmarks.brand_probe._script.POSTGRESQL`.
        dialect: Its statement texts.
        errors: The exceptions a failed statement raises.
        COLD_FIGURE: The entry of `cold_start` a cold start must keep low: the data
            directory's pages still cached once the eviction is done.
    """

    brand = POSTGRESQL
    dialect: Dialect = POSTGRESQL_DIALECT
    errors: tuple[type[BaseException], ...] = (psycopg.Error,)
    COLD_FIGURE = 'cached_pages_after_eviction'

    def __init__(self, server: PostgresServer, other: MysqlServer, database: str) -> None:
        """Describe the target; nothing is connected.

        Parameters:
            server: The owned PostgreSQL server.
            other: The owned MySQL server, which must not run during a timed session.
            database: The database holding the copied schema.
        """
        self.server = server
        self.other = other
        self.database = database

    def connect(self) -> Any:
        """Open a connection in autocommit mode, without automatic prepared statements.

        A statement executed several times on one connection is otherwise prepared by
        psycopg from its fifth execution, which MySQLdb never does. JSON comes back as
        text (`register_json_as_text`).

        Returns:
            A psycopg connection to the database.
        """
        connection = self.server.connect(self.database)
        connection.prepare_threshold = None
        register_json_as_text(connection)
        return connection

    def is_running(self) -> bool:
        """Return whether the server answers."""
        return self.server.is_running()

    def other_running(self) -> bool:
        """Return whether the owned MySQL server runs, by its pid file alone."""
        return self.other.pid() is not None

    def held(self) -> contextlib.AbstractContextManager[None]:
        """Hold the lock that keeps other harness commands off the server.

        Returns:
            The lock's context.
        """
        return self.server.held()

    def memory_scope(self) -> ScopeMemory:
        """Read the server's memory scope, checked against its budget.

        Returns:
            The scope's accounting.

        Raises:
            ServerError: As `benchmarks.pg_server.PostgresServer.held_to_budget` raises.
        """
        return self.server.held_to_budget()

    def cold_start(self) -> dict[str, Any]:
        """Stop the server, evict its data directory from the page cache, and start it.

        Returns:
            The data directory's files and pages, and how many of its pages were cached
            once it had stopped and once they had been evicted.
        """
        cold = self.server.cold_restart()
        return {
            'restart': 'cold_restart',
            'files': cold.after.files,
            'pages': cold.after.pages,
            'cached_pages_at_stop': cold.before.cached_pages,
            self.COLD_FIGURE: cold.after.cached_pages,
        }

    def environment(self) -> dict[str, Any]:
        """Return the server's entries for a result's environment.

        Returns:
            What `benchmarks.pg_server.server_environment` records.
        """
        return pg_server.server_environment(self.server)

    @staticmethod
    def driver() -> dict[str, str]:
        """Return the driver's name and versions.

        Returns:
            psycopg's version, its implementation, and the libpq version.
        """
        return {
            'name': 'psycopg',
            'version': psycopg.__version__,
            'implementation': psycopg.pq.__impl__,
            'libpq': str(psycopg.pq.version()),
        }

    @staticmethod
    def column_classes(description: Sequence[Any]) -> list[ColumnClass]:
        """Classify a result's columns by their PostgreSQL types.

        Parameters:
            description: The cursor's description.

        Returns:
            `ColumnClass.SINGLE` for ``real``, `ColumnClass.JSON` for ``json`` and
            ``jsonb``, and `ColumnClass.VALUE` for every other column.
        """
        classes = []
        for column in description:
            if column.type_code == PG_FLOAT4_OID:
                classes.append(ColumnClass.SINGLE)
            elif column.type_code in PG_JSON_OIDS:
                classes.append(ColumnClass.JSON)
            else:
                classes.append(ColumnClass.VALUE)
        return classes

    @staticmethod
    def failure(error: BaseException) -> str:
        """Say how a statement failed.

        Parameters:
            error: The driver's exception.

        Returns:
            ``timeout`` when the server canceled it, else ``error``. The server cancels
            a statement at its ``statement_timeout`` and at a cancel request, and the
            driver raises the same exception for both; the message recorded beside the
            outcome says which.
        """
        return 'timeout' if isinstance(error, psycopg.errors.QueryCanceled) else 'error'

    @staticmethod
    def error_class(error: BaseException) -> str:
        """Name the kind of a statement's failure.

        Parameters:
            error: The driver's exception.

        Returns:
            Its class's name, and its SQLSTATE where it carries one.
        """
        name = type(error).__name__
        state = error.sqlstate if isinstance(error, psycopg.Error) else None
        return name if state is None else f'{name} {state}'

    @staticmethod
    def broken(connection: Any) -> bool:
        """Say whether a failure left a connection unusable.

        Parameters:
            connection: A psycopg connection.

        Returns:
            Whether psycopg found it broken or closed.
        """
        return bool(connection.broken or connection.closed)

    @staticmethod
    def transaction_open(connection: Any) -> bool | None:
        """Say whether a connection has a transaction open, from libpq's own status.

        Parameters:
            connection: A psycopg connection.

        Returns:
            Whether its status is anything but idle; a ``ROLLBACK`` with none open would
            write a warning to the server's log.
        """
        return bool(connection.info.transaction_status != psycopg.pq.TransactionStatus.IDLE)

    @staticmethod
    def explain(cursor: Any, text: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Record a statement's plan with ``EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)``.

        Parameters:
            cursor: A cursor on a connection set up for the block.
            text: The statement.

        Returns:
            The summary (`pg_plan_summary`) and the plan whole with its shape.
        """
        cursor.execute(f'EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {text}')
        value = cursor.fetchall()[0][0]
        document = json.loads(value) if isinstance(value, (str, bytes)) else value
        summary, shape = pg_plan_summary(document)
        return summary, {'shape_tree': shape, 'explain_json': document}


#: The server a session runs on.
Target = MysqlTarget | PostgresTarget
