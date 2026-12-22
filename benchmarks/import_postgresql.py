"""Import runs into the harness-owned PostgreSQL server: ``bench_import --brand postgresql``.

A PostgreSQL run is the MySQL run's sequence -- the same scenario, groups, holdings,
workers, warm-up, extra groups and metrics -- with the import's configuration naming the
PostgreSQL brand, the server's socket directory as its host, the database ``--database``
names and the account running the harness (`PostgresTarget.database_section`). Each run
imports into a schema of that database, named as a MySQL run's schema is; the database
itself must exist, and is never created or dropped here.

What differs from a MySQL run, and why:

- **The server.** The server ``--server-file`` names (`benchmarks.pg_server`) is held by
  its lock for the whole command, started in its memory scope if it is down and stopped
  again after, and refused while the harness's MySQL server or any other PostgreSQL server
  of this account runs, since each is sized from the same memory budget
  (`PostgresTarget.hold`).
- **A fresh server.** Before each timed import the server is restarted cold: stopped, its
  data directory evicted from the page cache, and started
  (`benchmarks.pg_server.PostgresServer.cold_restart`), the counterpart of MySQL's clean
  restart onto ``O_DIRECT`` files. A start that leaves more of the directory cached than
  ``scenarios/brand_probe.toml`` allows fails the run. Each run's details record the
  figures (``cold_starts``) beside the restarts' times.
- **Server counters.** A PostgreSQL run records one counter's movement over the run,
  ``import.server.wal_bytes``: how far the server's write-ahead log advanced, which is
  every byte of log the server wrote meanwhile (`WAL_POSITION`). MySQL's status counters
  and checkpoint age are not recorded (`NOT_RECORDED`).
- **The client environment.** Every ``PG`` variable is removed from the command's
  environment and ``PGPORT`` set to the owned server's port before any program runs
  (`set_client_environment`), so the import's connections reach that server and no other.
- **Modes.** ``--coordinator`` and ``--importers`` run as on MySQL, their registry read
  from the PostgreSQL schema (`PostgresImportBench._registry`); the modes in
  `NOT_MEASURED` are refused, each with its reason.
- **What is dropped.** PostgreSQL cuts a name longer than `NAME_BYTES` bytes to that
  length, so a longer database name, or a schema name any run of the command would make,
  is refused before anything is dropped; so is a schema of the command's that holds a copy
  ``benchmarks.brand_copy`` loaded, which keeps the MySQL schema's name
  (`PostgresImportBench.check_session`).

Every run records ``import.server.schema_bytes``, the bytes of the schema's relations
(`PostgresImportBench.schema_bytes`), and ``import.server.scope_peak_bytes``, the server
scope's ``memory.peak`` since the run's fresh start, as a MySQL run held to its scope does.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import time
from typing import TYPE_CHECKING, Any

import psycopg

from benchmarks.app_servers import ServerError
from benchmarks.bench_import import CLOCK_POLL_S, CLOCK_WAIT_LIMIT_S, ImportBench
from benchmarks.bench_server import (
    ADDED_GENERATION_COLUMN,
    buffer_pool_size,
    obs_general_table,
    query,
)
from benchmarks.bench_server import server_environment as mysql_environment
from benchmarks.brand_copy._record import read_completion
from benchmarks.brand_probe import load_cold_start_limits
from benchmarks.monitor import InvocationMonitor, RunFailedError
from benchmarks.opus_config_file import DatabaseSection
from benchmarks.pg_dialect import quote_identifier
from benchmarks.pg_server import PORT, PostgresServer, load_postgres_config, os_user
from benchmarks.pg_server import server_environment as postgres_environment
from benchmarks.web_postgresql import (
    BRAND,
    COLD_FIGURE,
    CONFIG_BRAND,
    cold_start_limit,
    require_alone,
    require_no_other_postmaster,
)
from import_tests.tools import build_run, schema_copy
from import_tests.tools.golden_io import DatabaseCredentials

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from benchmarks.bench_server import MysqlServer

__all__ = [
    'BRAND',
    'NAME_BYTES',
    'NOT_MEASURED',
    'NOT_RECORDED',
    'SECOND_CLOCK',
    'PostgresImportBench',
    'PostgresInvocationMonitor',
    'PostgresTarget',
    'brand_refusals',
    'hold_import_server',
    'import_server_facts',
    'postgres_target',
    'require_sized_pool',
    'require_whole_names',
    'set_client_environment',
]

#: The counter a PostgreSQL run records, and the query that reads it: the write-ahead
#: log's current position in bytes, whose movement over a run is the log written.
WAL_COUNTER = 'wal_bytes'
WAL_POSITION = "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), '0/0')"

#: The most bytes of a name PostgreSQL keeps (``NAMEDATALEN`` less one); it cuts a longer
#: name to this length.
NAME_BYTES = 63

#: The server's clock in UTC (the harness's connections are in UTC) to the second, as the
#: bundle registry records the time an import of a bundle began.
SECOND_CLOCK = "date_trunc('second', localtimestamp)"

#: The MySQL server variable holding the buffer pool's size.
POOL_SETTING = 'innodb_buffer_pool_size'

#: The modes a PostgreSQL run refuses, by option, and why.
NOT_MEASURED = {
    '--register-only': 'a registration timed alone is not measured on PostgreSQL; a '
    '--coordinator run records it as import.registration.wall_s',
    '--workers-sweep': 'its row counts are statements of MySQL',
    '--reuse-schema': 'its copies are made by the MySQL schema copy, with a version restamp '
    'of MySQL',
}

#: What a MySQL run records that a PostgreSQL run does not, and why.
NOT_RECORDED = {
    'import.server.<counter>': "MySQL's global status counters (bench_import.IMPORT_COUNTERS) "
    "are MySQL's; the write-ahead log written is recorded instead, as import.server.wal_bytes",
    'import.server.peak_checkpoint_age_bytes': "InnoDB's checkpoint age has no PostgreSQL "
    'counterpart',
}


def brand_refusals(args: argparse.Namespace) -> list[str]:
    """Name the options a run's brand refuses.

    Parameters:
        args: The command line.

    Returns:
        One sentence per refused option: on MySQL ``--database``; on PostgreSQL a missing
        ``--database``, ``--memory-scope``, which that server always runs in, and each mode
        of `NOT_MEASURED`.
    """
    if args.brand != BRAND:
        if args.database is not None:
            return ['--database names a PostgreSQL database; a MySQL run imports into schemas']
        return []
    refused = []
    if args.database is None:
        refused.append('--brand postgresql needs --database NAME, a database the server has')
    if args.memory_scope:
        refused.append(
            '--memory-scope is for MySQL: the PostgreSQL server always runs in its memory scope'
        )
    given = {
        '--register-only': args.register_only,
        '--workers-sweep': args.workers_sweep is not None,
        '--reuse-schema': args.reuse_schema is not None,
    }
    refused.extend(
        f'{option} is not run on PostgreSQL: {NOT_MEASURED[option]}'
        for option, present in given.items()
        if present
    )
    return refused


def set_client_environment() -> None:
    """Leave this process's environment fit for the programs a PostgreSQL run starts.

    The import's configuration names the host, database and user; the port is not a setting
    it reads, so libpq takes it from ``PGPORT``, which is set to the owned server's. Every
    other ``PG`` variable is removed, so none can send a connection elsewhere. Every program
    the run starts inherits the environment (`import_tests.tools.build_run.run_environment`).
    """
    for name in [name for name in os.environ if name.startswith('PG')]:
        del os.environ[name]
    os.environ['PGPORT'] = str(PORT)


@dataclasses.dataclass(frozen=True)
class PostgresTarget:
    """The PostgreSQL server and database a run imports into.

    Attributes:
        server: The owned server.
        database: The database the run's schemas are made in.
        cold_start_limit: The most `benchmarks.web_postgresql.COLD_FIGURE` a cold start may
            leave.
    """

    server: PostgresServer
    database: str
    cold_start_limit: int

    def database_section(self) -> DatabaseSection:
        """Return the ``[database]`` table every run's configuration is given.

        Returns:
            The brand, the server's socket directory as its host, the database, and the
            account running the harness, with no password.
        """
        return DatabaseSection(
            brand=CONFIG_BRAND,
            host=str(self.server.config.socket_dir),
            database=self.database,
            user=os_user(),
            password='',  # nosec B106 - peer authentication takes none
        )

    def credentials(self) -> DatabaseCredentials:
        """Return how the import suite's tools reach the database, as the configuration does."""
        section = self.database_section()
        return DatabaseCredentials(
            host=section.host,
            user=section.user,
            password=section.password,
            brand=section.brand,
            database=section.database,
        )

    def connect(self) -> psycopg.Connection[Any]:
        """Open the harness's own connection to the database, in autocommit, in UTC.

        Returns:
            The connection.

        Raises:
            ServerError: If the server refuses it, as it does a database that does not
                exist.
        """
        try:
            connection = self.server.connect(self.database)
        except psycopg.OperationalError as err:
            raise ServerError(f'cannot connect to database {self.database}: {err}') from err
        connection.execute("SET TIME ZONE 'UTC'")
        return connection

    def hold(self, mysql: MysqlServer) -> contextlib.ExitStack:
        """Take what a command's import runs need of the owned PostgreSQL server.

        The server's lock is held, so no other harness command uses it meanwhile; it is
        started if it is down and stopped again on exit if so, checked to be held to its
        budget, and the database is checked to exist.

        Parameters:
            mysql: The owned MySQL server, which must not be running.

        Returns:
            A stack that releases what was taken when it closes.

        Raises:
            ServerError: If the MySQL server or another PostgreSQL server runs, another
                command holds the lock, the server cannot be started or is not held to its
                budget, or the database does not exist.
        """
        require_alone(mysql)
        require_no_other_postmaster(self.server.config.datadir)
        stack = contextlib.ExitStack()
        try:
            stack.enter_context(self.server.held())
            stack.enter_context(self.server.running())
            self.server.held_to_budget()
            self.connect().close()
        except BaseException:
            stack.close()
            raise
        return stack

    def cold_restart(self) -> dict[str, int]:
        """Restart the server cold and check that the start was cold.

        Returns:
            The data directory's files and pages, the pages cached once the server had
            stopped (``cached_pages_at_stop``), and `COLD_FIGURE`.

        Raises:
            ServerError: If `COLD_FIGURE` exceeds `cold_start_limit`.
        """
        cold = self.server.cold_restart()
        figures = {
            'files': cold.after.files,
            'pages': cold.after.pages,
            'cached_pages_at_stop': cold.before.cached_pages,
            COLD_FIGURE: cold.after.cached_pages,
        }
        if figures[COLD_FIGURE] > self.cold_start_limit:
            raise ServerError(
                f'the cold start left {COLD_FIGURE} {figures[COLD_FIGURE]}, above the limit '
                f'of {self.cold_start_limit} that scenarios/brand_probe.toml sets'
            )
        return figures


def postgres_target(server_file: Path, database: str) -> PostgresTarget:
    """Describe the server and database a PostgreSQL run imports into; nothing is connected.

    Parameters:
        server_file: A file in the form of ``server.toml`` naming the server.
        database: The database.

    Returns:
        The target.

    Raises:
        ServerError: If the database's name is longer than `NAME_BYTES` bytes, or the
            server file cannot be read or used, or names no cold-start limit.
    """
    require_whole_names('database', [database])
    try:
        config = load_postgres_config(path=server_file)
    except OSError as err:
        raise ServerError(f'cannot read the server file {server_file}: {err}') from err
    return PostgresTarget(
        PostgresServer(config),
        database=database,
        cold_start_limit=cold_start_limit(load_cold_start_limits()),
    )


def require_whole_names(kind: str, names: Sequence[str]) -> None:
    """Refuse names PostgreSQL would cut to `NAME_BYTES` bytes.

    Parameters:
        kind: What the names name, for the message.
        names: The names.

    Raises:
        ServerError: Naming each name longer than `NAME_BYTES` bytes.
    """
    long = [name for name in names if len(name.encode()) > NAME_BYTES]
    if len(long) > 0:
        raise ServerError(
            f'PostgreSQL cuts a name to {NAME_BYTES} bytes, so it would take each {kind} '
            f'name {long} for another: shorten the session label or the database name'
        )


def hold_import_server(mysql: MysqlServer, target: PostgresTarget | None) -> contextlib.ExitStack:
    """Take the server a command's import runs write to.

    Parameters:
        mysql: The owned MySQL server.
        target: The PostgreSQL server and database, or None for a MySQL run.

    Returns:
        On PostgreSQL what `PostgresTarget.hold` returns; on MySQL the server running, and
        stopped on exit if it was started here.

    Raises:
        ServerError: As `PostgresTarget.hold` raises; and with ``--memory-scope``, while
            any PostgreSQL server of this account runs, or for a MySQL server running
            outside its scope, the message saying how to start it in it; and for a MySQL
            server whose buffer pool is not the one the runs' restarts give it
            (`require_sized_pool`).
    """
    if target is not None:
        return target.hold(mysql)
    if mysql.memory_scope:
        require_no_other_postmaster(None)
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(mysql.running())
        if mysql.memory_scope:
            mysql.held_to_budget()
        require_sized_pool(mysql)
    except BaseException:
        stack.close()
        raise
    return stack


def require_sized_pool(mysql: MysqlServer) -> None:
    """Refuse a running MySQL server whose buffer pool a restart by this command would change.

    The environment records the running server's settings before the first run, and every
    run restarts the server first, sizing its pool by whether the command holds it to its
    memory scope (`benchmarks.bench_server.buffer_pool_size`). A server started the other
    way, or with another budget, would be recorded with a pool its runs did not have.

    Parameters:
        mysql: The owned MySQL server, running.

    Raises:
        ServerError: Naming both sizes and how to start the server as the command would.
    """
    with contextlib.closing(mysql.connect()) as connection:
        running = int(query(connection, f'SELECT @@GLOBAL.{POOL_SETTING}')[0][0])
    sized = buffer_pool_size(mysql.config.memory_budget_bytes, memory_scope=mysql.memory_scope)
    if running != sized:
        start = 'start --memory-scope' if mysql.memory_scope else 'start'
        raise ServerError(
            f'the owned MySQL server runs with {POOL_SETTING} {running}, and this command '
            f'restarts it with {sized}: stop it with `python -m benchmarks.bench_server stop` '
            f'and start it with `python -m benchmarks.bench_server {start}`, or leave it '
            'stopped for the command to start'
        )


def import_server_facts(mysql: MysqlServer, target: PostgresTarget | None) -> dict[str, Any]:
    """Return the result environment's entries for the server the runs write to.

    Parameters:
        mysql: The owned MySQL server.
        target: The PostgreSQL server and database, or None for a MySQL run.

    Returns:
        What `benchmarks.pg_server.server_environment` records, with the ``database`` and
        `NOT_RECORDED`, on PostgreSQL; what `benchmarks.bench_server.server_environment`
        records on MySQL, with the scope's ``memory.max`` for a server held to its scope.
        Either way ``import_measurement`` names the scope's ``memory.max``, None for a
        server held to no scope, so that imports held to another scope or to none are
        refused a place in the same file (`benchmarks.results.PINNED_ENVIRONMENT_KEYS`).
    """
    if target is not None:
        facts = {
            **postgres_environment(target.server),
            'database': target.database,
            'not_recorded': dict(NOT_RECORDED),
        }
    else:
        facts = mysql_environment(mysql)
        if mysql.memory_scope:
            facts['server_scope_memory_max_bytes'] = mysql.held_to_budget().memory_max
    facts['import_measurement'] = {
        'server_scope_memory_max_bytes': facts.get('server_scope_memory_max_bytes')
    }
    return facts


class PostgresInvocationMonitor(InvocationMonitor):
    """The import monitor, checking each bundle import's rows on the PostgreSQL server."""

    def __init__(self, *, connect: Callable[[], psycopg.Connection[Any]], **options: Any) -> None:
        """Prepare to watch one run.

        Parameters:
            connect: Opens a connection to the run's database.
            **options: What `benchmarks.monitor.InvocationMonitor` takes; its server is not
                connected to.
        """
        super().__init__(**options)
        self._connect = connect

    def check_bundles_landed(self, bundles: Sequence[str]) -> None:
        """Check that the permanent ``obs_general`` holds a row for every bundle.

        As `benchmarks.monitor.InvocationMonitor.check_bundles_landed` does, in the
        PostgreSQL schema.

        Parameters:
            bundles: The bundles the invocation imports.

        Raises:
            RunFailedError: Naming every bundle with no row.
        """
        if len(bundles) == 0:
            return
        added = (
            ''
            if self.generation is None
            else f' AND {quote_identifier(ADDED_GENERATION_COLUMN)} = %s'
        )
        parameters = [list(bundles), *(() if self.generation is None else (self.generation,))]
        try:
            with contextlib.closing(self._connect()) as connection:
                table = obs_general_table(connection, self._schema)
                present = {
                    str(row[0])
                    for row in connection.execute(
                        f'SELECT DISTINCT bundle_id FROM {quote_identifier(self._schema)}.'  # nosec B608 - quoted identifiers
                        f'{quote_identifier(table)} WHERE bundle_id = ANY(%s){added}',
                        parameters,
                    ).fetchall()
                }
        except psycopg.Error as err:
            raise RunFailedError(
                f'cannot read the observations of {self._schema} after importing '
                f'{list(bundles)}: {err}'
            ) from err
        missing = [bundle for bundle in bundles if bundle not in present]
        if len(missing) > 0:
            where = '' if self.generation is None else f' in generation {self.generation}'
            raise RunFailedError(
                f'after importing {list(bundles)}, {self._schema}.{table} has no row{where} '
                f'for {missing}: the invocation did not write the permanent tables'
            )


class PostgresImportBench(ImportBench):
    """Runs one side's import runs into a database of the owned PostgreSQL server."""

    def __init__(self, *, target: PostgresTarget, **options: Any) -> None:
        """Prepare to run imports.

        Parameters:
            target: The PostgreSQL server and database.
            **options: What `benchmarks.bench_import.ImportBench` takes; its MySQL server
                is never connected to.
        """
        super().__init__(**options)
        self.target = target

    def fresh_server(self, run: dict[str, Any], before: str) -> None:
        """Restart the server cold before a timed import, and record it.

        Parameters:
            run: The result run, whose ``server_restarts`` detail gains the restart's
                wall-clock and whose ``cold_starts`` detail its figures, under `before`.
            before: What the restart precedes.
        """
        started = time.perf_counter()
        figures = self.target.cold_restart()
        run['details'].setdefault('server_restarts', {})[before] = time.perf_counter() - started
        run['details'].setdefault('cold_starts', {})[before] = figures

    def _monitor(self, schema: str, timing_file: Path, config_file: Path) -> InvocationMonitor:
        """Return a monitor for one run into one schema of the database."""

        def expand(groups: Sequence[str]) -> list[list[str]]:
            """Expand descriptor groups with the side's own interpreter."""
            env = {**os.environ, 'OPUS_CONFIG': str(config_file)}
            expanded: list[list[str]] = self.side.probe(
                ['expand', json.dumps(list(groups))], env=env
            )
            return expanded

        return PostgresInvocationMonitor(
            connect=self.target.connect,
            server=self.server,
            schema=schema,
            spelling=self.spelling,
            expand=expand,
            timing_file=None if self.spelling.timing_json is None else timing_file,
            excluded_pids=lambda: {pid for pid in (self.target.server.pid(),) if pid is not None},
        )

    def check_session(self, indices: Sequence[int]) -> None:
        """Refuse a command whose runs would drop what they must not.

        Every schema the runs may drop or copy into is named here: the warm-up's, and
        each index's with each suffix of a finalized run's extra schemas (``_largest``,
        ``_incremental``).

        Parameters:
            indices: The indices of the schemas the command's runs make or drop.

        Raises:
            ServerError: If a schema's name is longer than `NAME_BYTES` bytes, or a schema
                holds a copy (`require_no_copy`).
        """
        schemas = [
            self.schema_name('warmup'),
            *(
                self.schema_name(index, suffix)
                for index in indices
                for suffix in ('', '_largest', '_incremental')
            ),
        ]
        self.require_no_copy(schemas)

    def require_no_copy(self, schemas: Sequence[str]) -> None:
        """Refuse to drop a schema that holds a copy ``benchmarks.brand_copy`` loaded.

        A copy keeps the MySQL schema's name, which is the name a run of the same scale,
        side and session gives its schema; a copy is known by the completion record its
        load left as the schema's comment (`benchmarks.brand_copy._record.read_completion`).

        Parameters:
            schemas: The schemas about to be dropped, or copied into.

        Raises:
            ServerError: If a schema of them exists and holds a copy, or a name is longer
                than `NAME_BYTES` bytes.
        """
        require_whole_names('schema', schemas)
        with contextlib.closing(self.target.connect()) as connection:
            found = connection.execute(
                "SELECT nspname, obj_description(oid, 'pg_namespace') FROM pg_namespace "
                'WHERE nspname = ANY(%s) ORDER BY nspname',
                [list(schemas)],
            ).fetchall()
        copies = [str(name) for name, comment in found if read_completion(comment) is not None]
        if len(copies) > 0:
            raise ServerError(
                f'schema {copies[0]} of database {self.target.database} holds a copy that '
                'brand_copy loaded, and an import run would drop it: import into another '
                f'database, or drop the copy deliberately (`DROP SCHEMA '
                f'{quote_identifier(copies[0])} CASCADE`) and run again'
            )

    def drop(self, schema: str) -> None:
        """Drop a schema of the database if it exists, unless it holds a copy."""
        self.require_no_copy([schema])
        build_run.drop_schema(self.target.credentials(), schema)

    def credentials(self) -> DatabaseCredentials:
        """Return how `build_run.perform_run` reaches the database."""
        return self.target.credentials()

    def database_section(self) -> DatabaseSection:
        """Return the ``[database]`` table every run's configuration is given."""
        return self.target.database_section()

    def clone(self, source: str, target: str) -> float:
        """Copy a schema of the database into a new one, and return the seconds it took.

        The new one is dropped first if it exists, unless it holds a copy.
        """
        self.require_no_copy([target])
        started = time.perf_counter()
        schema_copy.clone_schema(self.target.credentials(), source, target)
        return time.perf_counter() - started

    #: The server counters whose movement over a run is recorded.
    counters = (WAL_COUNTER,)

    @staticmethod
    def _wal(connection: psycopg.Connection[Any]) -> dict[str, int]:
        """Return the write-ahead log's position (`WAL_POSITION`) as the run's counter."""
        row = connection.execute(WAL_POSITION).fetchone()
        assert row is not None
        return {WAL_COUNTER: int(row[0])}

    def _status(self) -> dict[str, int]:
        """Return the write-ahead log's position now."""
        with contextlib.closing(self.target.connect()) as connection:
            return self._wal(connection)

    def landed(self, schema: str) -> tuple[dict[str, int], dict[str, int]]:
        """Return the write-ahead log's position now, and a schema's rows per bundle."""
        with contextlib.closing(self.target.connect()) as connection:
            position = self._wal(connection)
            observations = (
                f'{quote_identifier(schema)}.'
                f'{quote_identifier(obs_general_table(connection, schema))}'
            )
            rows = connection.execute(
                f'SELECT bundle_id, count(*) FROM {observations} GROUP BY bundle_id'  # nosec B608 - quoted identifiers
            ).fetchall()
        return position, {str(bundle): int(count) for bundle, count in rows}

    def schema_bytes(self, schema: str) -> int:
        """Return the bytes of a schema's relations: every table's, with its indexes and TOAST."""
        with contextlib.closing(self.target.connect()) as connection:
            row = connection.execute(
                'SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0) FROM pg_class c '
                'JOIN pg_namespace n ON n.oid = c.relnamespace '
                "WHERE n.nspname = %s AND c.relkind IN ('r', 'p', 'm')",
                [schema],
            ).fetchone()
        assert row is not None
        return int(row[0])

    def scope_peak(self) -> int | None:
        """Return the server scope's ``memory.peak`` since the server last started."""
        return self.target.server.held_to_budget().peak

    def _registry(self, schema: str) -> list[dict[str, Any]]:
        """Return a schema's bundle registry, in registration order.

        As `benchmarks.bench_import.ImportBench._registry` does, in the PostgreSQL schema;
        the ``state`` is its enum value's text.
        """
        columns = ('bundle_id', 'size_estimate', 'state', 'rows_done')
        with contextlib.closing(self.target.connect()) as connection:
            rows = connection.execute(
                'SELECT bundle_id, size_estimate::bigint, state::text, rows_done::bigint '  # nosec B608 - quoted identifier
                f'FROM {quote_identifier(schema)}.import_bundle ORDER BY bundle_number'
            ).fetchall()
        return [dict(zip(columns, row, strict=True)) for row in rows]

    def _wait_past_registered_start(self, schema: str, bundle: str) -> None:
        """Wait until the server's UTC clock is later than a bundle's registered start.

        As `benchmarks.bench_import.ImportBench._wait_past_registered_start` does, with the
        clock to the second (`SECOND_CLOCK`), so that the wait ends once the second of the
        registered start has passed whole.
        """
        deadline = time.monotonic() + CLOCK_WAIT_LIMIT_S
        with contextlib.closing(self.target.connect()) as connection:
            found = connection.execute(
                'SELECT count(*) FROM information_schema.tables WHERE table_schema = %s '
                "AND table_name = 'import_bundle'",
                [schema],
            ).fetchone()
            if found is None or int(found[0]) == 0:
                return
            statement = (
                f'SELECT {SECOND_CLOCK} > started_at::timestamp '  # nosec B608 - quoted identifier
                f'FROM {quote_identifier(schema)}.import_bundle '
                'WHERE bundle_id = %s AND started_at IS NOT NULL'
            )
            while True:
                rows = connection.execute(statement, [bundle]).fetchall()
                if len(rows) == 0 or rows[0][0]:
                    return
                if time.monotonic() >= deadline:
                    raise RunFailedError(
                        f'the server clock did not pass the registered start of {bundle} '
                        f'in {schema} within {CLOCK_WAIT_LIMIT_S} s'
                    )
                time.sleep(CLOCK_POLL_S)

    def _server_now(self) -> tuple[Any, Any]:
        """Return the server's clock, in UTC, as a time column compares it and as recorded.

        Both are to the second (`SECOND_CLOCK`), as the bundle registry records a start and
        as MySQL's clock reads, so that an import that begins in the same second as this
        reading counts as begun no earlier.
        """
        with contextlib.closing(self.target.connect()) as connection:
            row = connection.execute(f'SELECT {SECOND_CLOCK}, {SECOND_CLOCK}').fetchone()
        assert row is not None
        return row[0], row[1]

    def _rows_written_since(
        self, schema: str, bundle: str, since: tuple[Any, Any]
    ) -> tuple[int, int]:
        """Count a bundle's ``obs_general`` rows, and those written before a moment.

        As `benchmarks.bench_import.ImportBench._rows_written_since` does.
        """
        local, utc = since
        q_schema = quote_identifier(schema)
        with contextlib.closing(self.target.connect()) as connection:
            base = obs_general_table(connection, schema)
            observations = f'{q_schema}.{quote_identifier(base)}'
            stamped = connection.execute(
                'SELECT count(*) FROM information_schema.columns WHERE table_schema = %s '
                "AND table_name = %s AND column_name = 'timestamp'",
                [schema, base],
            ).fetchone()
            if stamped is not None and int(stamped[0]) > 0:
                row = connection.execute(
                    'SELECT count(*), count(*) FILTER (WHERE "timestamp"::timestamp < %s) '  # nosec B608 - quoted identifiers
                    f'FROM {observations} WHERE bundle_id = %s',
                    [local, bundle],
                ).fetchone()
                assert row is not None
                return int(row[0]), int(row[1])
            counted = connection.execute(
                f'SELECT count(*) FROM {observations} WHERE bundle_id = %s',  # nosec B608 - quoted identifiers
                [bundle],
            ).fetchone()
            registry = connection.execute(
                'SELECT state::text, started_at::timestamp, rows_done '  # nosec B608 - quoted identifier
                f'FROM {q_schema}.import_bundle WHERE bundle_id = %s',
                [bundle],
            ).fetchall()
        assert counted is not None
        rows = int(counted[0])
        reloaded = (
            len(registry) == 1
            and registry[0][0] == 'done'
            and registry[0][1] is not None
            and registry[0][1] >= utc
            and int(registry[0][2]) == rows
        )
        return rows, 0 if reloaded else rows
