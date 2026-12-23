"""What a web run on PostgreSQL needs of the harness's PostgreSQL server and of the copy.

`benchmarks.bench_web` times the web application on PostgreSQL with ``--brand
postgresql``, against a copy of a MySQL import that ``python -m benchmarks.brand_copy
load-postgresql --application-layout`` loaded into the harness-owned PostgreSQL server
(`benchmarks.pg_server`). The application, its scenarios, its caches and every check on
them are the ones a MySQL run makes; what differs is the server and the copy, and that is
here (`PostgresWeb`):

- **The copy.** A schema whose load left no completion record of the application layout
  is refused, as is one that is not the load a clean ``brand_copy verify`` recorded, on
  this server (`PostgresWeb.require_copy`, `require_verified_server`,
  `require_verified_load`).
- **The configuration.** The application connects through the server's socket directory,
  as the account running the harness (the database user of its name, admitted by
  ``peer`` with no password), to the copy's database, with the copy's schema on its
  search path (`PostgresWeb.database_section`, `PostgresWeb.client_environment`). A
  measured side whose application connects anywhere else under that configuration (to
  another server too, told by its identity), or cannot connect at all, is refused before
  anything is saved or timed (`PostgresWeb.require_served`).
- **The search tables.** A run on PostgreSQL runs no step of the side's ``opus_import``,
  and the side's own reset option is such a step. One ``TRUNCATE`` empties
  ``user_searches`` and ``search_results`` and leaves each identity where it was, so a new
  search's id is above every id the tables held, as the side's own reset leaves it; the
  cache that reset flushes is restarted by every reset of a web run anyway
  (`PostgresWeb.reset_search_tables`).
- **The cold start.** The server is stopped, its data directory evicted from the page
  cache, and the server started again (`benchmarks.pg_server.PostgresServer.cold_restart`);
  a start that left more of the data directory cached than ``scenarios/brand_probe.toml``
  allows a PostgreSQL cold start fails the run (`PostgresWeb.cold_restart`).
- **The rows a command writes.** The tables the application writes and the version row
  the harness restamps (`SAVED_TABLES`) are saved into a schema of the harness's own
  before anything runs and put back when the command ends, so the copy ends the command
  holding the rows it held before (`PostgresWeb.save_rows`, `PostgresWeb.restore_rows`).
- **What a MySQL run records and this one does not**, with the reason (`NOT_APPLICABLE`),
  and the steps it makes another way (`REPLACED_STEPS`), both recorded in the result's
  environment.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg

from benchmarks.app_servers import ServerError
from benchmarks.bench_server import (
    SCHEMA_ROW_READY_STATE,
    SCHEMA_VERSION_TABLE,
)
from benchmarks.brand_copy import (
    APPLICATION_LAYOUT,
    SAVED_MARK,
    SAVED_SUFFIX,
    CopyError,
    completion_problems,
    read_postgres_completion,
)
from benchmarks.opus_config_file import DatabaseSection
from benchmarks.pg_dialect import quote_identifier
from benchmarks.pg_server import PORT, os_user
from benchmarks.side_probe import SERVER_IDENTITY_QUERY
from benchmarks.sides import SideError

#: The directory each process of the machine is listed under.
PROC = Path('/proc')

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from benchmarks.bench_server import MysqlServer
    from benchmarks.brand_copy import VerifiedCopy
    from benchmarks.memory_scope import ScopeMemory
    from benchmarks.pg_server import PostgresServer

#: The brand as a result labels it.
BRAND = 'postgresql'

#: The brand as the application's configuration spells it.
CONFIG_BRAND = 'PostgreSQL'

#: The tables a reset empties, as the side's own reset option empties them on MySQL.
SEARCH_TABLES = ('user_searches', 'search_results')

#: The tables whose rows a command saves before it runs and puts back when it ends: those
#: the application writes (its searches, its cart and its sessions) and the version row
#: the harness restamps. A table the copy lacks is left out.
SAVED_TABLES = ('user_searches', 'search_results', 'cart', 'django_session', SCHEMA_VERSION_TABLE)

#: The table of the saved schema holding each saved table's identity sequence and its
#: state, which putting the rows back sets again.
SAVED_SEQUENCES = 'bench_web_saved_sequences'

#: The longest name PostgreSQL keeps whole, in bytes; a longer one is cut short.
MAX_IDENTIFIER_BYTES = 63

#: The figure of a cold start that says whether it was cold: the data directory's pages
#: still cached once the eviction is done. ``scenarios/brand_probe.toml``'s
#: ``[cold_start.postgresql]`` table sets its limit under this name.
COLD_FIGURE = 'cached_pages_after_eviction'

#: What a MySQL web run records for each scenario that a PostgreSQL run leaves out, and
#: why; a result's environment records it as ``not_applicable``, beside the options a
#: PostgreSQL run refuses.
NOT_APPLICABLE = {
    'server_counters': (
        "MySQL's global status counters (web.<state>.<scenario>.server.*): InnoDB's "
        'buffer pool reads, read-ahead and pages read, connections, sort-merge passes, '
        'on-disk temporary tables and statements stopped at the time limit'
    ),
    'statements': (
        "the statements a scenario executed, counted from MySQL's performance_schema "
        'statement digests'
    ),
    'top_statements': 'the statement shapes with the most latency, from the same digests',
    'promotion_carts': (
        "a promotion's window times the side's opus_import --carry-over-sessions-from, "
        "and a run on PostgreSQL runs no step of the side's opus_import"
    ),
    'app_cold_only': (
        'the app-cold pass alone exists to serve a schema beside an incremental update, '
        'and a run on PostgreSQL serves a copy of a MySQL import, beside which no update '
        'is made'
    ),
}

#: The steps of a MySQL web run that a PostgreSQL run makes another way, and how; a
#: result's environment records it as ``replaced_steps``.
REPLACED_STEPS = {
    'reset_search_tables': (
        'TRUNCATE of user_searches and search_results by the harness, since '
        "a run on PostgreSQL runs no step of the side's opus_import"
    ),
    'database_restart': (
        "pg_server's cold restart: the server stopped, its data directory evicted from "
        'the page cache, and the server started again'
    ),
}


def rows(
    connection: psycopg.Connection[Any], statement: str, parameters: Sequence[Any] = ()
) -> list[tuple[Any, ...]]:
    """Run one statement and return its rows.

    Parameters:
        connection: An open connection.
        statement: The SQL, with ``%s`` for each parameter.
        parameters: Its parameters.

    Returns:
        Every row, as tuples; empty for a statement that returns none.
    """
    cursor = connection.execute(statement, parameters)
    if cursor.description is None:
        return []
    return list(cursor.fetchall())


def saved_schema_name(schema: str) -> str:
    """Name the schema a command saves a copy's rows into.

    Parameters:
        schema: The copy's schema.

    Returns:
        The name, `SAVED_SUFFIX` after the copy's.

    Raises:
        ServerError: If PostgreSQL would cut the name short.
    """
    name = f'{schema}{SAVED_SUFFIX}'
    if len(name.encode()) > MAX_IDENTIFIER_BYTES:
        raise ServerError(
            f'schema {name} is longer than PostgreSQL keeps ({MAX_IDENTIFIER_BYTES} bytes); '
            f'serve a copy with a shorter name'
        )
    return name


def require_verified_server(copy: VerifiedCopy, datadir: Path) -> None:
    """Refuse a PostgreSQL server other than the one a copy was verified on.

    Parameters:
        copy: The verified copy.
        datadir: The data directory of the server about to be used.

    Raises:
        CopyError: Naming both data directories, if they differ.
    """
    if datadir.resolve() != copy.data_directory.resolve():
        raise CopyError(
            f'database {copy.database} was verified on the PostgreSQL server of '
            f'{copy.data_directory}, not on the one of {datadir}'
        )


def require_verified_load(copy: VerifiedCopy, name: str, live: dict[str, Any] | None) -> None:
    """Refuse a live copy that is not the load a copy's verification read.

    A load deletes only its own dump directory's verifications, so a copy loaded again
    from another dump keeps an older directory's; the completion record the live copy
    holds says which load it is.

    Parameters:
        copy: The verified copy.
        name: The copy read: ``postgresql`` or ``reload``.
        live: The completion record the live copy holds now, or None.

    Raises:
        CopyError: Naming each difference and the ``verify`` command to run, if the live
            record is not the one the verification recorded.
    """
    problems = completion_problems(name, live, copy.loads[name] or {})
    if len(problems) > 0:
        raise CopyError(
            'the copy is not the load that was verified: '
            + '; '.join(problems)
            + f'; run python -m benchmarks.brand_copy verify --dir {copy.directory} '
            f'--database {copy.database}'
        )


def require_alone(mysql: MysqlServer) -> None:
    """Refuse to time PostgreSQL while the harness's MySQL server runs.

    Each server is sized from the same memory budget, so two would hold the machine to
    two budgets and compete for it.

    Parameters:
        mysql: The owned MySQL server.

    Raises:
        ServerError: If it runs.
    """
    if mysql.pid() is not None:
        raise ServerError(
            'the owned MySQL server is running: stop it with '
            '`python -m benchmarks.bench_server stop` before timing PostgreSQL'
        )


@dataclasses.dataclass(frozen=True)
class Postmaster:
    """A running PostgreSQL server of this account, as its command line shows it.

    Attributes:
        pid: Its process id.
        binary: The ``postgres`` binary it runs.
        datadir: The data directory its ``-D`` names, or None if its command line names
            none.
    """

    pid: int
    binary: Path
    datadir: Path | None


def _data_directory(command: Sequence[str]) -> Path | None:
    """Return the data directory a ``postgres`` command line's ``-D`` names, or None."""
    for index, argument in enumerate(command):
        if argument == '-D' and index + 1 < len(command):
            return Path(command[index + 1])
        if argument.startswith('-D') and len(argument) > 2:
            return Path(argument[2:])
    return None


def running_postmasters(proc: Path = PROC) -> list[Postmaster]:
    """Find the PostgreSQL servers this account runs, whichever installation they are of.

    A server is a process of this account whose command line's first word is a binary
    named ``postgres`` and whose parent's is not: its own children are ``postgres`` too,
    and rewrite their command lines. Only each process's owner, command line and parent
    are read.

    Parameters:
        proc: The directory the processes are listed under.

    Returns:
        Each server, in process id order.
    """
    account = os.getuid()
    commands: dict[int, list[str]] = {}
    parents: dict[int, int] = {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != account:
                continue
            raw = (entry / 'cmdline').read_bytes()
            stat = (entry / 'stat').read_text()
        except OSError:
            continue  # it ended meanwhile
        commands[int(entry.name)] = raw.decode(errors='replace').split('\0')
        parents[int(entry.name)] = int(stat.rsplit(')', 1)[1].split()[1])

    def is_postgres(pid: int) -> bool:
        command = commands.get(pid, [])
        return len(command) > 0 and Path(command[0]).name == 'postgres'

    return [
        Postmaster(pid, Path(commands[pid][0]), _data_directory(commands[pid]))
        for pid in sorted(commands)
        if is_postgres(pid) and not is_postgres(parents[pid])
    ]


def require_no_other_postmaster(own: Path | None, proc: Path = PROC) -> None:
    """Refuse to time a web session beside a PostgreSQL server that is not its own.

    Each server is sized from the same memory budget, so two would hold the machine to
    two budgets and compete for it. Nothing is signaled.

    Parameters:
        own: The data directory of the server the session serves from, or None for a
            MySQL session, which no PostgreSQL server may run beside.
        proc: The directory the processes are listed under.

    Raises:
        ServerError: If any server of this account (`running_postmasters`) runs from
            another data directory, or from one its command line does not name; the
            message names each, and how to stop it.
    """
    mine = None if own is None else own.resolve()
    others = [
        server
        for server in running_postmasters(proc)
        if mine is None
        or server.datadir is None
        or not server.datadir.is_absolute()
        or server.datadir.resolve() != mine
    ]
    if len(others) == 0:
        return
    lines = [
        f'process {server.pid} ({server.binary}), data directory '
        + (
            f'{server.datadir}: stop it with `{server.binary.with_name("pg_ctl")} stop -D '
            f'{server.datadir} -m fast`'
            if server.datadir is not None
            else 'not on its command line: stop it with its own pg_ctl'
        )
        for server in others
    ]
    raise ServerError(
        'a PostgreSQL server of this account other than the one this session serves from '
        'is running, which a timed session must not compete with (a harness server stops '
        'with `python -m benchmarks.pg_server [--server-file FILE] stop`):\n  ' + '\n  '.join(lines)
    )


def cold_start_limit(limits: Mapping[str, Mapping[str, int]]) -> int:
    """Return the most `COLD_FIGURE` a PostgreSQL cold start may leave.

    Parameters:
        limits: ``scenarios/brand_probe.toml``'s limits, by brand
            (`benchmarks.brand_probe.load_cold_start_limits`).

    Returns:
        Its ``[cold_start.postgresql]`` table's `COLD_FIGURE`.

    Raises:
        ServerError: If the file sets none.
    """
    figures = limits.get(BRAND, {})
    if COLD_FIGURE not in figures:
        raise ServerError(f'scenarios/brand_probe.toml sets no cold_start.{BRAND}.{COLD_FIGURE}')
    return int(figures[COLD_FIGURE])


class PostgresWeb:
    """The PostgreSQL server a web run serves from, and the copy it serves.

    Attributes:
        server: The owned PostgreSQL server.
        database: The database holding the copy.
        schema: The copy's schema, which the application puts on its search path.
        cold_start_limit: The most `COLD_FIGURE` a cold start may leave.
        verified: The copy's clean verification (`benchmarks.brand_copy.read_verified_copy`),
            whose load the live copy must still be.
        saved_schema: The schema `save_rows` saves the copy's rows into.
        restore_pending: Whether the saved schema holds rows not yet put back.
    """

    def __init__(
        self,
        server: PostgresServer,
        *,
        database: str,
        schema: str,
        cold_start_limit: int,
        verified: VerifiedCopy,
    ) -> None:
        """Describe the server and the copy; nothing is connected.

        Parameters:
            server: The owned PostgreSQL server.
            database: The database holding the copy.
            schema: The copy's schema.
            cold_start_limit: The most `COLD_FIGURE` a cold start may leave.
            verified: The copy's clean verification.

        Raises:
            ServerError: If the saved schema's name would be cut short.
        """
        self.server = server
        self.database = database
        self.schema = schema
        self.cold_start_limit = cold_start_limit
        self.verified = verified
        self.saved_schema = saved_schema_name(schema)
        self.restore_pending = False
        self._saved_made = False
        self._cold_starts: dict[str, dict[str, int]] = {}

    def connect(self) -> psycopg.Connection[Any]:
        """Open the harness's own connection to the copy's database, in autocommit mode.

        Returns:
            The connection.

        Raises:
            ServerError: If the server refuses it, as it does a database that does not
                exist.
        """
        try:
            return self.server.connect(self.database)
        except psycopg.OperationalError as err:
            raise ServerError(f'cannot connect to database {self.database}: {err}') from err

    def database_section(self) -> DatabaseSection:
        """Return the ``[database]`` table the application's configuration is given.

        Returns:
            The brand, the server's socket directory as its host, the copy's database,
            and the account running the harness, with no password.
        """
        return DatabaseSection(
            brand=CONFIG_BRAND,
            host=str(self.server.config.socket_dir),
            database=self.database,
            user=os_user(),
            password='',  # nosec B106 - peer authentication takes none
        )

    @staticmethod
    def client_environment(config_file: Path) -> dict[str, str]:
        """Return the environment the side's programs run under.

        The configuration names the host, database and user; the port is not a setting
        the application reads, so libpq takes it from ``PGPORT``, which names the owned
        server's. Every other ``PG`` variable is left out, so none can send a connection
        elsewhere.

        Parameters:
            config_file: The ``OPUS_CONFIG`` to name.

        Returns:
            This process's environment without its ``PG`` variables, with ``PGPORT``
            the owned server's port and the configuration file named.
        """
        env = {name: value for name, value in os.environ.items() if not name.startswith('PG')}
        env['PGPORT'] = str(PORT)
        env['OPUS_CONFIG'] = str(config_file)
        return env

    def hold(self, mysql: MysqlServer) -> contextlib.ExitStack:
        """Take what a command's web runs need of the owned PostgreSQL server.

        The server's lock is held (`benchmarks.pg_server.PostgresServer.held`), so no other
        harness command uses the server meanwhile, and the server is started if it is down
        and stopped again on exit if so. A server already running is checked to be held to
        the budget the configuration names, as one started here is, before anything is
        saved or recorded.

        Parameters:
            mysql: The owned MySQL server, which must not be running (`require_alone`).

        Returns:
            A stack that releases what was taken when it closes.

        Raises:
            ServerError: If the MySQL server runs, another PostgreSQL server runs
                (`require_no_other_postmaster`), another command holds the lock, or the
                server cannot be started or is not held to its budget
                (`benchmarks.pg_server.PostgresServer.held_to_budget`).
        """
        require_alone(mysql)
        require_no_other_postmaster(self.server.config.datadir)
        stack = contextlib.ExitStack()
        try:
            stack.enter_context(self.server.held())
            stack.enter_context(self.server.running())
            self.server.held_to_budget()
        except BaseException:
            stack.close()
            raise
        return stack

    def memory_scope(self) -> ScopeMemory:
        """Read the server's memory scope, checked against its budget.

        Returns:
            The scope's accounting.

        Raises:
            ServerError: As `benchmarks.pg_server.PostgresServer.held_to_budget` raises.
        """
        return self.server.held_to_budget()

    def require_copy(self, connection: psycopg.Connection[Any]) -> dict[str, Any]:
        """Refuse a schema that is not a finished copy in the application layout.

        Parameters:
            connection: A connection to the copy's database.

        Returns:
            What the result's environment records of the copy: its database and schema,
            its layout, its dump's fingerprint and when its load finished.

        Raises:
            ServerError: If the schema has no completion record, its load gave it one
                text collation rather than the application layout, or the server or the
                load is not the one `verified` names (`require_verified_server`,
                `require_verified_load`).
        """
        record = read_postgres_completion(connection, self.schema)
        load = (
            'python -m benchmarks.brand_copy load-postgresql --application-layout '
            f'--database {self.database}'
        )
        if record is None:
            raise ServerError(
                f'database {self.database} holds no schema {self.schema} that a load '
                f'finished: load the copy with `{load}`'
            )
        if record.get('layout') != APPLICATION_LAYOUT:
            raise ServerError(
                f'schema {self.schema} of database {self.database} holds a copy in one text '
                f'collation, not in the application layout the web application runs on: '
                f'load it again with `{load} --replace`'
            )
        try:
            require_verified_server(self.verified, self.server.config.datadir)
            require_verified_load(self.verified, 'postgresql', record)
        except CopyError as err:
            raise ServerError(str(err)) from err
        return {
            'database': self.database,
            'schema': self.schema,
            'layout': record['layout'],
            'dump': record['dump'],
            'finished': record.get('finished'),
        }

    @staticmethod
    def server_identity(connection: psycopg.Connection[Any]) -> list[str]:
        """Return the identity of the server a connection reaches, as the side probe reads it.

        Parameters:
            connection: The harness's own connection to the copy's database.

        Returns:
            The server's system identifier and the time its postmaster started, in
            seconds since the epoch, both as text (`benchmarks.side_probe.SERVER_IDENTITY_QUERY`).
        """
        return [str(value) for value in rows(connection, SERVER_IDENTITY_QUERY)[0]]

    def require_served(
        self, ask: Callable[[], Mapping[str, Any]], connection: psycopg.Connection[Any]
    ) -> None:
        """Refuse a measured side whose application would not serve the copy.

        Parameters:
            ask: Asks the side's application, under the configuration written for it,
                which server, database and schema it connects to (``side_probe
                database``); raises `benchmarks.sides.SideError` when it cannot say.
            connection: The harness's own connection to the copy's database, whose server
                identity (`server_identity`) the application's must equal.

        Raises:
            ServerError: Saying what it connected to instead, unless it connected to
                PostgreSQL, on the server the harness's connection reaches (the same
                system identifier and postmaster start time), to the copy's database,
                resolving unqualified names in the copy's schema; or naming the failure,
                when it could not connect, as an application that predates PostgreSQL
                cannot.
        """
        heading = (
            f"the measured side's application does not serve the copy, schema {self.schema} "
            f'of PostgreSQL database {self.database}'
        )
        try:
            connected = ask()
        except SideError as err:
            raise ServerError(
                f'{heading}: under the configuration written for it, it could not say '
                f'which database it connects to: {err}'
            ) from err
        vendor = connected.get('vendor')
        identity = self.server_identity(connection)
        served = (vendor, connected.get('database'), connected.get('schema'))
        if served == (BRAND, self.database, self.schema) and connected.get('server') == identity:
            return
        if served == (BRAND, self.database, self.schema):
            instead = (
                f'PostgreSQL database {self.database} on a server identified as '
                f"{connected.get('server')}, not the harness's, identified as {identity} "
                '(system identifier, postmaster start)'
            )
        elif vendor == BRAND:
            schema = connected.get('schema')
            instead = f'PostgreSQL database {connected.get("database")}, resolving unqualified ' + (
                'names in no schema' if schema is None else f'names in schema {schema}'
            )
        else:
            instead = f'a {vendor} server, database {connected.get("name")}'
        raise ServerError(f'{heading}: it connected to {instead} instead')

    def environment(self, copy: Mapping[str, Any]) -> dict[str, Any]:
        """Return the result environment's entries of a PostgreSQL web run.

        Parameters:
            copy: What `require_copy` returned.

        Returns:
            ``copy``, ``served_schema``, ``not_applicable`` (`NOT_APPLICABLE`) and
            ``replaced_steps`` (`REPLACED_STEPS`).
        """
        return {
            'copy': dict(copy),
            'served_schema': self.schema,
            'not_applicable': NOT_APPLICABLE,
            'replaced_steps': REPLACED_STEPS,
        }

    @staticmethod
    def connection_limit(connection: psycopg.Connection[Any]) -> int:
        """Return the server's ``max_connections``.

        Parameters:
            connection: A connection to the server.

        Returns:
            The limit, which `benchmarks.web_command.require_connection_room` holds the
            run's request slots to.
        """
        return int(rows(connection, 'SHOW max_connections')[0][0])

    def _qualified(self, table: str, schema: str | None = None) -> str:
        """Return a table's quoted name in the copy's schema, or in another.

        Parameters:
            table: The table.
            schema: Its schema; the copy's when None.

        Returns:
            Both, quoted.
        """
        return f'{quote_identifier(self.schema if schema is None else schema)}.{quote_identifier(table)}'

    def reset_search_tables(self, connection: psycopg.Connection[Any]) -> None:
        """Empty the copy's search tables, keeping their identities where they are.

        Parameters:
            connection: A connection to the copy's database.
        """
        tables = ', '.join(self._qualified(table) for table in SEARCH_TABLES)
        rows(connection, f'TRUNCATE {tables}')

    def restamp_version(self, connection: psycopg.Connection[Any], version: int) -> str | None:
        """Set the version in the copy's version row, leaving its state alone.

        Only a ``ready`` row is changed, as `benchmarks.bench_server.restamp_version`
        changes a MySQL schema's, and the change is committed before this returns.

        Parameters:
            connection: An autocommit connection to the copy's database (`connect`).
            version: The version to record, that of the side about to serve the copy.

        Returns:
            The row's state, or None when the copy has no version table or the table is
            empty.

        Raises:
            ServerError: If the table holds more than one row, which no side would serve.
        """
        found = rows(
            connection,
            'SELECT COUNT(*) FROM information_schema.tables '
            'WHERE table_schema = %s AND table_name = %s',
            [self.schema, SCHEMA_VERSION_TABLE],
        )
        if int(found[0][0]) == 0:
            return None
        table = self._qualified(SCHEMA_VERSION_TABLE)
        states = rows(connection, f'SELECT state FROM {table}')  # nosec B608 - quoted identifier
        if len(states) == 0:
            return None
        if len(states) > 1:
            raise ServerError(
                f'schema {self.schema} has {len(states)} schema_version rows, not one; no '
                'side would serve it'
            )
        state = str(states[0][0])
        if state == SCHEMA_ROW_READY_STATE:
            # Committed when the block ends, on the harness's autocommit connection
            # (`connect`), so the application's first connection reads the new version
            # however soon the harness's own connection is closed after it.
            with connection.transaction():
                rows(connection, f'UPDATE {table} SET version = %s', [version])  # nosec B608 - quoted identifier
        return state

    def cold_restart(self, prefix: str) -> dict[str, int]:
        """Restart the server cold and check that the start was cold.

        Parameters:
            prefix: The scenario the start comes before, ``web.<state>.<scenario>``,
                which `take_cold_starts` records it under.

        Returns:
            The data directory's files and pages, the pages cached once the server had
            stopped (``cached_pages_at_stop``), and `COLD_FIGURE`.

        Raises:
            ServerError: If `COLD_FIGURE` exceeds `cold_start_limit`, naming the figure,
                its value and the limit; or as the restart raises.
        """
        cold = self.server.cold_restart()
        figures = {
            'files': cold.after.files,
            'pages': cold.after.pages,
            'cached_pages_at_stop': cold.before.cached_pages,
            COLD_FIGURE: cold.after.cached_pages,
        }
        self._cold_starts[prefix] = figures
        if figures[COLD_FIGURE] > self.cold_start_limit:
            raise ServerError(
                f'{prefix}: the cold start left {COLD_FIGURE} {figures[COLD_FIGURE]}, above '
                f'the limit of {self.cold_start_limit} that scenarios/brand_probe.toml sets'
            )
        return figures

    def take_cold_starts(self) -> dict[str, dict[str, int]]:
        """Return the cold starts made since the last call, by scenario, and forget them.

        Returns:
            What `cold_restart` returned, under the prefix it was given.
        """
        taken, self._cold_starts = self._cold_starts, {}
        return taken

    def drop_leftover(self, connection: psycopg.Connection[Any]) -> bool:
        """Drop a saved schema an earlier command left, putting its rows back first.

        When its `SAVED_MARK` table holds a row, that command saved the copy's rows and
        ended before it put them back, so the copy holds what that command's runs wrote and
        the saved schema the only copy of the rows before them. They are put back first
        (`restore_rows`'s transaction), and the schema is dropped only once they are.

        Parameters:
            connection: A connection to the copy's database.

        Returns:
            Whether rows were put back.

        Raises:
            ServerError: Naming the schema, if it exists without the `SAVED_MARK` table, so
                that the harness did not make it, or if putting its rows back fails; either
                way it is left as it is.
        """
        found = rows(
            connection, 'SELECT COUNT(*) FROM pg_namespace WHERE nspname = %s', [self.saved_schema]
        )
        if int(found[0][0]) == 0:
            return False
        marked = rows(
            connection,
            'SELECT COUNT(*) FROM information_schema.tables '
            'WHERE table_schema = %s AND table_name = %s',
            [self.saved_schema, SAVED_MARK],
        )
        if int(marked[0][0]) == 0:
            raise ServerError(
                f'schema {self.saved_schema} of database {self.database} exists and the '
                f'harness did not make it (it holds no {SAVED_MARK} table): drop or rename '
                f'it to serve schema {self.schema}'
            )
        mark = self._qualified(SAVED_MARK, self.saved_schema)
        pending = int(rows(connection, f'SELECT COUNT(*) FROM {mark}')[0][0])  # nosec B608 - quoted identifier
        if pending > 0:
            try:
                self._put_back(connection)
            except psycopg.Error as err:
                raise ServerError(
                    f'schema {self.saved_schema} of database {self.database} holds the rows '
                    f'of schema {self.schema} that an earlier web run saved and did not put '
                    f'back, and putting them back failed ({err}): copy them from its tables '
                    f'into schema {self.schema}, then drop {self.saved_schema}'
                ) from err
        rows(connection, f'DROP SCHEMA {quote_identifier(self.saved_schema)} CASCADE')
        return pending > 0

    def _tables_present(self, connection: psycopg.Connection[Any], schema: str) -> list[str]:
        """Return the tables of `SAVED_TABLES` a schema holds, in that order.

        Parameters:
            connection: A connection to the copy's database.
            schema: The schema.

        Returns:
            Their names.
        """
        present = {
            str(name)
            for (name,) in rows(
                connection,
                'SELECT table_name FROM information_schema.tables WHERE table_schema = %s '
                "AND table_type = 'BASE TABLE' AND table_name = ANY(%s)",
                [schema, list(SAVED_TABLES)],
            )
        }
        return [table for table in SAVED_TABLES if table in present]

    def _sequences(self, connection: psycopg.Connection[Any], tables: Sequence[str]) -> list[str]:
        """Return the identity and serial sequences of the copy's tables.

        Parameters:
            connection: A connection to the copy's database.
            tables: The tables.

        Returns:
            Each sequence's name as ``pg_get_serial_sequence`` gives it, quoted and
            qualified, ready to name the sequence in a statement.
        """
        found = []
        for table in tables:
            for (name,) in rows(
                connection,
                'SELECT pg_get_serial_sequence(%s, column_name) FROM information_schema.columns '
                'WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position',
                [self._qualified(table), self.schema, table],
            ):
                if name is not None:
                    found.append(str(name))
        return found

    def save_rows(self, connection: psycopg.Connection[Any]) -> list[str]:
        """Save the rows of the copy's `SAVED_TABLES` into `saved_schema`.

        The schema is made, in one transaction with the empty, transactional `SAVED_MARK`
        table, so that a schema of its name without the mark is never the harness's; then a
        `SAVED_SEQUENCES` table, and a table like each of the copy's `SAVED_TABLES` (same
        columns in the same order, and nothing else). Then, in one transaction, each
        table's rows are copied into its like, each identity sequence's state into
        `SAVED_SEQUENCES`, and a row into the mark; `restore_pending` is set once it has
        committed. Call `drop_leftover` first.

        Parameters:
            connection: A connection to the copy's database.

        Returns:
            The tables saved.
        """
        saved = quote_identifier(self.saved_schema)
        tables = self._tables_present(connection, self.schema)
        with connection.transaction():
            rows(connection, f'CREATE SCHEMA {saved}')
            rows(
                connection,
                f'CREATE TABLE {self._qualified(SAVED_MARK, self.saved_schema)} (id integer)',
            )
        # Named as soon as it exists, so that a failure below still has it dropped.
        self._saved_made = True
        sequences_table = self._qualified(SAVED_SEQUENCES, self.saved_schema)
        rows(
            connection,
            f'CREATE TABLE {sequences_table} (sequence_name text NOT NULL, '
            'last_value bigint NOT NULL, is_called boolean NOT NULL)',
        )
        for table in tables:
            rows(
                connection,
                f'CREATE TABLE {self._qualified(table, self.saved_schema)} '
                f'(LIKE {self._qualified(table)})',
            )
        sequences = self._sequences(connection, tables)
        with connection.transaction():
            for table in tables:
                rows(
                    connection,
                    f'INSERT INTO {self._qualified(table, self.saved_schema)} '  # nosec B608 - quoted identifiers
                    f'SELECT * FROM {self._qualified(table)}',
                )
            for sequence in sequences:
                rows(
                    connection,
                    # The name is the server's own, quoted by pg_get_serial_sequence.
                    f'INSERT INTO {sequences_table} '  # nosec B608 - quoted identifiers
                    f'SELECT %s, last_value, is_called FROM {sequence}',
                    [sequence],
                )
            rows(
                connection,
                f'INSERT INTO {self._qualified(SAVED_MARK, self.saved_schema)} VALUES (1)',  # nosec B608 - quoted identifier
            )
        self.restore_pending = True
        return tables

    def restore_rows(self, connection: psycopg.Connection[Any]) -> None:
        """Put back the rows `save_rows` saved, then drop the saved schema.

        Parameters:
            connection: A connection to the copy's database.

        Raises:
            ServerError: Naming the saved schema, when its rows could not be put back; it
                is kept, holding the only copy of the copy's rows, and the next command on
                the copy puts them back (`drop_leftover`).
        """
        if not self._saved_made:
            return
        if self.restore_pending:
            try:
                self._put_back(connection)
            except psycopg.Error as err:
                raise ServerError(
                    f'schema {self.saved_schema} of database {self.database} is kept: it '
                    f'holds the only copy of the rows of schema {self.schema} that the runs '
                    f'changed, and putting them back failed ({err}); the next web run on the '
                    'copy puts them back'
                ) from err
        rows(connection, f'DROP SCHEMA {quote_identifier(self.saved_schema)} CASCADE')
        self._saved_made = False

    def _put_back(self, connection: psycopg.Connection[Any]) -> None:
        """Replace the copy's rows of each saved table with the saved ones, atomically.

        In one transaction, which is rolled back if a statement fails: every saved table
        of the copy is emptied, each is filled from its saved rows with their own ids, each
        identity sequence is set back to its saved state, and the mark is emptied. Each
        table is then analyzed, as the copy's load left it. `restore_pending` is cleared
        once the transaction has committed.

        Parameters:
            connection: A connection to the copy's database.

        Raises:
            psycopg.Error: If the transaction failed; the rows are where they were.
            ServerError: If the rows were put back and analyzing a table failed; the
                saved schema's mark is empty, so the next web run on the copy drops it.
        """
        tables = self._tables_present(connection, self.saved_schema)
        sequences_table = self._qualified(SAVED_SEQUENCES, self.saved_schema)
        with connection.transaction():
            if len(tables) > 0:
                targets = ', '.join(self._qualified(table) for table in tables)
                rows(connection, f'TRUNCATE {targets}')
            for table in tables:
                rows(
                    connection,
                    f'INSERT INTO {self._qualified(table)} OVERRIDING SYSTEM VALUE '  # nosec B608 - quoted identifiers
                    f'SELECT * FROM {self._qualified(table, self.saved_schema)}',
                )
            rows(
                connection,
                'SELECT setval(sequence_name::regclass, last_value, is_called) '  # nosec B608 - quoted identifier
                f'FROM {sequences_table}',
            )
            rows(connection, f'DELETE FROM {self._qualified(SAVED_MARK, self.saved_schema)}')  # nosec B608 - quoted identifier
        self.restore_pending = False
        for table in tables:
            try:
                rows(connection, f'ANALYZE {self._qualified(table)}')
            except psycopg.Error as err:
                raise ServerError(
                    f'the rows of schema {self.schema} were put back from schema '
                    f'{self.saved_schema}, but analyzing {table} failed ({err}); the saved '
                    'schema holds nothing left to put back, and the next web run on the copy '
                    'drops it'
                ) from err
