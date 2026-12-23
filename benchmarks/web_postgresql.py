"""What a web run on PostgreSQL needs of the harness's PostgreSQL server and of its schema.

`benchmarks.bench_web` times the web application on PostgreSQL with ``--brand
postgresql``, on the harness-owned PostgreSQL server (`benchmarks.pg_server`), against one
of two kinds of schema (`benchmarks.web_pg_served`): one that ``opus_import`` built in a
database of that server, or, with ``--copy``, a copy of a MySQL import that ``python -m
benchmarks.brand_copy load-postgresql --application-layout`` loaded there. The
application, its scenarios, its caches and every check on them are the ones a MySQL run
makes; what differs is the server and the schema, and that is here (`PostgresWeb`):

- **The schema.** A schema an import built is refused unless it holds one ``ready``
  version row and no copy's completion record
  (`benchmarks.web_pg_served.require_import_built`). A copy whose load left no
  completion record of the application layout is refused, as is one that is not the load
  a clean ``brand_copy verify`` recorded, on this server (`PostgresWeb.require_copy`,
  `require_verified_server`, `require_verified_load`).
- **The configuration.** The application connects through the server's socket directory,
  as the account running the harness (the database user of its name, admitted by
  ``peer`` with no password), to the schema's database, with the schema on its search
  path (`PostgresWeb.database_section`, `PostgresWeb.client_environment`). A measured side
  whose application connects anywhere else under that configuration (to another server
  too, told by its identity), or cannot connect at all, is refused before anything is
  saved or timed (`PostgresWeb.require_served`).
- **The search tables.** On a schema an import built, the side's own reset option
  empties them, as on MySQL. A run on a copy runs no step of the side's ``opus_import``,
  and that option is such a step: one ``TRUNCATE`` empties ``user_searches`` and
  ``search_results`` and leaves each identity where it was, so a new search's id is above
  every id the tables held, as the side's own reset leaves it; the cache that reset
  flushes is restarted by every reset of a web run anyway
  (`PostgresWeb.reset_search_tables`).
- **The cold start.** The server is stopped, its data directory evicted from the page
  cache, and the server started again (`benchmarks.pg_server.PostgresServer.cold_restart`);
  a start that left more of the data directory cached than ``scenarios/brand_probe.toml``
  allows a PostgreSQL cold start fails the run (`PostgresWeb.cold_restart`).
- **The rows a command writes.** On a copy, the tables the application writes and the
  version row the harness restamps are saved into a schema of the harness's own before
  anything runs and put back when the command ends, so the copy ends the command holding
  the rows it held before (`PostgresWeb.saved`). A schema an import built keeps what the
  runs write, as a MySQL schema does.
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
    CopyError,
    completion_problems,
    read_postgres_completion,
)
from benchmarks.opus_config_file import DatabaseSection
from benchmarks.pg_server import PORT, os_user
from benchmarks.side_probe import SERVER_IDENTITY_QUERY
from benchmarks.sides import SideError
from benchmarks.web_pg_served import (
    COPY_ORIGIN,
    IMPORT_ORIGIN,
    SavedRows,
    qualified,
    require_import_built,
    rows,
    version_states,
)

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

#: The tables a reset of a copy empties, as the side's own reset option empties them.
SEARCH_TABLES = ('user_searches', 'search_results')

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
        "the harness makes a promotion's source schema, and saves and puts back the served "
        "schema's sessions and cart rows around it, with statements of MySQL alone"
    ),
    'app_cold_only': (
        'the app-cold pass alone exists to serve a schema beside an incremental update, '
        'which bench_generation makes on MySQL alone, and a web run on PostgreSQL holds '
        "the server's lock for itself and restarts the server cold"
    ),
}

#: The step of a MySQL web run that a run on a copy makes another way, and how.
HARNESS_RESET = 'reset_search_tables'

#: The steps of a MySQL web run that a PostgreSQL run makes another way, and how; a
#: result's environment records them as ``replaced_steps``: `HARNESS_RESET` on a copy
#: alone, since on a schema an import built the side's own reset runs.
REPLACED_STEPS = {
    HARNESS_RESET: (
        'TRUNCATE of user_searches and search_results by the harness, since '
        "a run on a copy runs no step of the side's opus_import"
    ),
    'database_restart': (
        "pg_server's cold restart: the server stopped, its data directory evicted from "
        'the page cache, and the server started again'
    ),
}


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
    """The PostgreSQL server a web run serves from, and the schema it serves.

    Attributes:
        server: The owned PostgreSQL server.
        database: The database holding the schema.
        schema: The schema, which the application puts on its search path.
        cold_start_limit: The most `COLD_FIGURE` a cold start may leave.
        verified: For a copy, its clean verification
            (`benchmarks.brand_copy.read_verified_copy`), whose load the live copy must
            still be; None for a schema an import built.
        saved: For a copy, its rows a command saves and puts back; None for a schema an
            import built, whose rows nothing saves.
    """

    def __init__(
        self,
        server: PostgresServer,
        *,
        database: str,
        schema: str,
        cold_start_limit: int,
        verified: VerifiedCopy | None,
    ) -> None:
        """Describe the server and the schema; nothing is connected.

        Parameters:
            server: The owned PostgreSQL server.
            database: The database holding the schema.
            schema: The schema.
            cold_start_limit: The most `COLD_FIGURE` a cold start may leave.
            verified: A copy's clean verification, or None to serve a schema an import
                built.

        Raises:
            ServerError: If a copy's saved schema's name would be cut short.
        """
        self.server = server
        self.database = database
        self.schema = schema
        self.cold_start_limit = cold_start_limit
        self.verified = verified
        self.saved = None if verified is None else SavedRows(database=database, schema=schema)
        self._cold_starts: dict[str, dict[str, int]] = {}

    @property
    def origin(self) -> str:
        """The kind of schema served: `COPY_ORIGIN` or `IMPORT_ORIGIN`."""
        return IMPORT_ORIGIN if self.verified is None else COPY_ORIGIN

    def connect(self) -> psycopg.Connection[Any]:
        """Open the harness's own connection to the schema's database, in autocommit mode.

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
            The brand, the server's socket directory as its host, the schema's database,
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

    def require_served_schema(self, connection: psycopg.Connection[Any]) -> dict[str, Any] | None:
        """Refuse a schema that is not one of the kind served (`origin`).

        Parameters:
            connection: A connection to the schema's database.

        Returns:
            For a copy, what `require_copy` returns; for a schema an import built, None.

        Raises:
            ServerError: As `require_copy` raises for a copy, and as
                `benchmarks.web_pg_served.require_import_built` raises otherwise.
        """
        if self.verified is not None:
            return self.require_copy(connection, self.verified)
        require_import_built(connection, database=self.database, schema=self.schema)
        return None

    def require_copy(
        self, connection: psycopg.Connection[Any], verified: VerifiedCopy
    ) -> dict[str, Any]:
        """Refuse a schema that is not a finished copy in the application layout.

        Parameters:
            connection: A connection to the copy's database.
            verified: The copy's clean verification.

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
            require_verified_server(verified, self.server.config.datadir)
            require_verified_load(verified, 'postgresql', record)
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
            connection: The harness's own connection to the schema's database.

        Returns:
            The server's system identifier and the time its postmaster started, in
            seconds since the epoch, both as text (`benchmarks.side_probe.SERVER_IDENTITY_QUERY`).
        """
        return [str(value) for value in rows(connection, SERVER_IDENTITY_QUERY)[0]]

    def require_served(
        self, ask: Callable[[], Mapping[str, Any]], connection: psycopg.Connection[Any]
    ) -> None:
        """Refuse a measured side whose application would not serve the schema.

        Parameters:
            ask: Asks the side's application, under the configuration written for it,
                which server, database and schema it connects to (``side_probe
                database``); raises `benchmarks.sides.SideError` when it cannot say.
            connection: The harness's own connection to the schema's database, whose
                server identity (`server_identity`) the application's must equal.

        Raises:
            ServerError: Saying what it connected to instead, unless it connected to
                PostgreSQL, on the server the harness's connection reaches (the same
                system identifier and postmaster start time), to the schema's database,
                resolving unqualified names in the schema; or naming the failure, when it
                could not connect, as an application that predates PostgreSQL cannot.
        """
        heading = (
            f"the measured side's application does not serve schema {self.schema} "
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

    def environment(self, copy: Mapping[str, Any] | None) -> dict[str, Any]:
        """Return the result environment's entries of a PostgreSQL web run.

        Parameters:
            copy: What `require_served_schema` returned: the copy's record, or None for a
                schema an import built.

        Returns:
            ``copy`` (None for a schema an import built), ``served_origin`` (`origin`),
            ``served_database``, ``served_schema``, ``not_applicable`` (`NOT_APPLICABLE`)
            and ``replaced_steps`` (`REPLACED_STEPS`, less `HARNESS_RESET` for a schema an
            import built, whose search tables the side's own reset empties).
        """
        return {
            'copy': None if copy is None else dict(copy),
            'served_origin': self.origin,
            'served_database': self.database,
            'served_schema': self.schema,
            'not_applicable': NOT_APPLICABLE,
            'replaced_steps': {
                step: how
                for step, how in REPLACED_STEPS.items()
                if step != HARNESS_RESET or self.saved is not None
            },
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

    def reset_search_tables(self, connection: psycopg.Connection[Any]) -> None:
        """Empty a copy's search tables, keeping their identities where they are.

        Parameters:
            connection: A connection to the copy's database.
        """
        tables = ', '.join(qualified(self.schema, table) for table in SEARCH_TABLES)
        rows(connection, f'TRUNCATE {tables}')

    def restamp_version(self, connection: psycopg.Connection[Any], version: int) -> str | None:
        """Set the version in the schema's version row, leaving its state alone.

        Only a ``ready`` row is changed, as `benchmarks.bench_server.restamp_version`
        changes a MySQL schema's, and the change is committed before this returns.

        Parameters:
            connection: An autocommit connection to the schema's database (`connect`).
            version: The version to record, that of the side about to serve the schema.

        Returns:
            The row's state, or None when the schema has no version table or the table
            is empty.

        Raises:
            ServerError: If the table holds more than one row, which no side would serve.
        """
        states = version_states(connection, self.schema)
        if states is None or len(states) == 0:
            return None
        if len(states) > 1:
            raise ServerError(
                f'schema {self.schema} has {len(states)} schema_version rows, not one; no '
                'side would serve it'
            )
        state = states[0]
        if state == SCHEMA_ROW_READY_STATE:
            table = qualified(self.schema, SCHEMA_VERSION_TABLE)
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
