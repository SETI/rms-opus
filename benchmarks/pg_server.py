"""The PostgreSQL server the harness owns, beside the MySQL server of `benchmarks.bench_server`.

Nothing here touches a server the harness did not start. The server runs from the
installation named in ``scenarios/server.toml``'s ``[postgresql]`` table, with its own
data directory and socket under that table's data root, and with ``postgresql.conf``
rendered from ``scenarios/postgresql.conf.template`` at every start. It listens on its
socket alone, and only the account running the harness may connect, as the database
user of the same name.

The server is sized from the memory budget in ``[mysql]``, so both servers are given the
same figure. MySQL reads its files with ``O_DIRECT``, so its buffer pool is all the cache
it has; PostgreSQL reads through the operating system's page cache as well. The
postmaster therefore always runs inside a systemd user scope whose ``MemoryMax`` is the
budget (and ``MemorySwapMax`` zero; `benchmarks.memory_scope`), so its shared buffers
and the page cache its processes fill are held to the budget together. A page that was
already cached when the scope started stays charged to the cgroup that first read it,
and the server reads it without the scope being charged, so only a start after the data
directory was evicted (a cold start, below) holds all of the server's cache to the
budget.
`PostgresServer.start` reads the running server's cgroup back and fails, stopping the
server, when the limit is not in force.

A cold start (`PostgresServer.cold_restart`) is a stop, the eviction of every file of
the data directory from the page cache (`benchmarks.page_cache`), and a start; it reports
how much of the data directory was still cached once the eviction was done.

Run as a command to manage the server between bench commands::

    python -m benchmarks.pg_server init     # create the data directory once
    python -m benchmarks.pg_server start
    python -m benchmarks.pg_server status
    python -m benchmarks.pg_server cold-restart
    python -m benchmarks.pg_server stop

``--memory-budget-gb`` replaces the budget ``server.toml`` gives, for that one command.
``--server-file`` names another file of the same form to read in place of
``server.toml``: a second installation, with its own data root and, in
``[postgresql]``'s ``scope_unit``, its own scope. ``[postgresql]``'s optional
``library_dir`` is put first on ``LD_LIBRARY_PATH`` for ``initdb`` and for every start
of ``postgres``, as ``[mysql]``'s is for mysqld: a library the installation's server
loads, such as its JIT provider's, that the machine does not hold where it looks.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import os
import pwd
import signal
import subprocess  # nosec B404 - the harness starts and stops its own servers
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg import pq

from benchmarks.app_servers import (
    START_TIMEOUT_S,
    STOP_TIMEOUT_S,
    ServerError,
    pid_alive,
    wait_for,
)
from benchmarks.bench_server import (
    GIB,
    MAX_SOCKET_PATH,
    MIB,
    SERVER_TOML,
    expand_path,
    load_server_config,
    redo_log_capacity,
)
from benchmarks.memory_scope import (
    ScopeMemory,
    check_scope,
    in_scope,
    process_cgroup,
    scope_command,
    scope_memory,
    wait_for_unit_gone,
)
from benchmarks.page_cache import CacheResidency, evict_page_cache, page_residency
from benchmarks.results import SCENARIOS_DIR, filesystem_type

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Sequence

    from psycopg.rows import TupleRow

PG_CONF_TEMPLATE = SCENARIOS_DIR / 'postgresql.conf.template'

KIB = 1024

#: PostgreSQL's block size, the unit ``shared_buffers`` is counted in.
BLOCK_SIZE = 8 * KIB

#: The server's default ``shared_buffers``, kept when the budget is below 1 GiB.
DEFAULT_SHARED_BUFFERS = 128 * MIB

#: The server's default port. It is never listened on; it names the socket file.
PORT = 5432

#: The database ``initdb`` creates for connections that name no other.
MAINTENANCE_DATABASE = 'postgres'

#: The systemd user scope the postmaster runs in.
SCOPE_UNIT = 'opus-bench-postgresql'

#: The environment variables libpq sends as session settings at every connection, which
#: no connection parameter overrides.
SESSION_ENVIRONMENT = ('PGDATESTYLE', 'PGGEQO', 'PGTZ')


def os_user() -> str:
    """Return the name of the account running this process.

    Returns:
        Its login name, from the password database rather than the environment. It is
        also the server's one database user.
    """
    return pwd.getpwuid(os.geteuid()).pw_name


def inherited_environment(given: Collection[str]) -> list[str]:
    """Name the libpq environment variables set that a connection would take a value from.

    Parameters:
        given: The connection parameters given, which their variables do not fill in.

    Returns:
        In name order, each variable set that fills in a connection parameter not given,
        as libpq lists them (``PGSERVICE`` among them, whose service then fills in
        others), and each of `SESSION_ENVIRONMENT` set.
    """
    names = {
        option.envvar.decode()
        for option in pq.Conninfo.get_defaults()
        if option.envvar is not None and option.keyword.decode() not in given
    }
    return sorted(name for name in names | set(SESSION_ENVIRONMENT) if name in os.environ)


def shared_buffers_size(budget_bytes: int) -> int:
    """Size ``shared_buffers`` from a memory budget by the documentation's rule.

    Parameters:
        budget_bytes: The memory treated as the server's.

    Returns:
        A quarter of the budget, in whole blocks, from 1 GiB of budget up; the server's
        default of 128 MiB below that, where the documentation names no figure.
    """
    if budget_bytes < GIB:
        return DEFAULT_SHARED_BUFFERS
    return budget_bytes // 4 // BLOCK_SIZE * BLOCK_SIZE


def _kilobytes(value: int) -> str:
    """Write a size the way ``postgresql.conf`` reads it.

    Parameters:
        value: Bytes, a whole number of kilobytes.

    Returns:
        The size with the ``kB`` unit.
    """
    return f'{value // KIB}kB'


def _megabytes(value: int) -> str:
    """Write a size the way ``postgresql.conf`` reads it, in its ``max_wal_size`` unit.

    Parameters:
        value: Bytes, a whole number of mebibytes.

    Returns:
        The size with the ``MB`` unit, which ``postgresql.conf`` counts in 1024 kB.
    """
    return f'{value // MIB}MB'


def _quote_conf_string(value: str) -> str:
    """Escape a value for a single-quoted ``postgresql.conf`` string.

    The configuration parser reads a backslash in such a string as the start of an
    escape, so a backslash is doubled as well.

    Parameters:
        value: The text.

    Returns:
        The text with each backslash and each single quote doubled.
    """
    return value.replace('\\', '\\\\').replace("'", "''")


def _quote_list_element(value: str) -> str:
    """Quote a value as one element of a comma-separated list setting.

    Without quotes PostgreSQL would split a path holding a comma into two elements.

    Parameters:
        value: The text, such as a directory.

    Returns:
        The text in double quotes, each double quote in it doubled.
    """
    return '"' + value.replace('"', '""') + '"'


@dataclass(frozen=True)
class PostgresConfig:
    """Where the owned PostgreSQL server lives and how it is sized.

    Attributes:
        basedir: The installation prefix; its ``bin`` holds ``postgres``, ``initdb`` and
            ``pg_ctl``.
        data_root: The directory holding the data directory, the socket, the server
            log and the lock file.
        memory_budget_bytes: The memory the sizing rules treat as the server's, and the
            ``MemoryMax`` of the scope it runs in.
        scope_unit: The systemd user scope the postmaster runs in.
        library_dir: A directory put first on ``LD_LIBRARY_PATH`` for ``initdb`` and
            ``postgres``, or None.
    """

    basedir: Path
    data_root: Path
    memory_budget_bytes: int
    scope_unit: str = SCOPE_UNIT
    library_dir: Path | None = None

    @property
    def datadir(self) -> Path:
        """The server's data directory."""
        return self.data_root / 'data'

    @property
    def socket_dir(self) -> Path:
        """The directory the server makes its socket in: the data root."""
        return self.data_root

    @property
    def socket(self) -> Path:
        """The server's Unix socket."""
        return self.socket_dir / f'.s.PGSQL.{PORT}'

    @property
    def conf_file(self) -> Path:
        """The rendered configuration file the server starts with."""
        return self.datadir / 'postgresql.conf'

    @property
    def hba_file(self) -> Path:
        """The rendered client authentication file."""
        return self.datadir / 'pg_hba.conf'

    @property
    def pid_file(self) -> Path:
        """The file the postmaster writes its process id to."""
        return self.datadir / 'postmaster.pid'

    @property
    def log_file(self) -> Path:
        """The file the server's own output is appended to."""
        return self.data_root / 'server.log'

    @property
    def lock_file(self) -> Path:
        """The file `PostgresServer.held` locks."""
        return self.data_root / 'harness.lock'

    def render_conf(self, template: str) -> str:
        """Fill the configuration template.

        Parameters:
            template: The text of ``postgresql.conf.template``.

        Returns:
            The configuration file.
        """
        return template.format(
            socket_dir=_quote_conf_string(_quote_list_element(str(self.socket_dir))),
            shared_buffers=_kilobytes(shared_buffers_size(self.memory_budget_bytes)),
            effective_cache_size=_kilobytes(self.memory_budget_bytes // KIB * KIB),
            max_wal_size=_megabytes(redo_log_capacity(self.memory_budget_bytes)),
        )

    def render_hba(self, user: str) -> str:
        """Write the client authentication file.

        Parameters:
            user: The account running the harness.

        Returns:
            One rule: that account, through the socket, as the database user of its own
            name (``peer``). Every other connection matches no rule and is refused.
        """
        return (
            '# Written by benchmarks/pg_server.py at every start: the account running the\n'
            '# harness, through the socket, as the database user of its own name.\n'
            f'local all "{user}" peer\n'
        )


def load_postgres_config(
    path: Path = SERVER_TOML, *, memory_budget_gb: float | None = None
) -> PostgresConfig:
    """Read ``server.toml``.

    Parameters:
        path: The file.
        memory_budget_gb: A budget in GiB to use instead of ``[mysql]``'s
            ``memory_budget_gb``, or None to use that.

    Returns:
        The PostgreSQL server's configuration, sized from ``[mysql]``'s budget unless
        another is given, in the scope ``[postgresql]``'s ``scope_unit`` names, or
        `SCOPE_UNIT` when it names none, with ``[postgresql]``'s ``library_dir``, which
        is none when the table names none or names it empty.

    Raises:
        ServerError: If the socket path would be too long, a path names an environment
            variable that is not set, or the budget given is not positive.
    """
    mysql_config, _ = load_server_config(path, memory_budget_gb=memory_budget_gb)
    with path.open('rb') as stream:
        table = tomllib.load(stream)['postgresql']
    library_dir = table.get('library_dir', '')
    config = PostgresConfig(
        basedir=expand_path(table['basedir']),
        data_root=expand_path(table['data_root']),
        memory_budget_bytes=mysql_config.memory_budget_bytes,
        scope_unit=table.get('scope_unit', SCOPE_UNIT),
        library_dir=None if library_dir == '' else expand_path(library_dir),
    )
    if len(str(config.socket).encode()) >= MAX_SOCKET_PATH:
        raise ServerError(f'the socket path {config.socket} is {MAX_SOCKET_PATH} bytes or more')
    if ',' in str(config.socket_dir):
        raise ServerError(
            f'the data root {config.socket_dir} holds a comma, which a connection reads as '
            'the end of one host and the start of another: name one without'
        )
    return config


@dataclass(frozen=True)
class ColdStart:
    """What a cold restart found.

    Attributes:
        before: The data directory's residency once the server had stopped.
        after: Its residency once every file had been evicted, just before the start.
    """

    before: CacheResidency
    after: CacheResidency


class PostgresServer:
    """The harness-owned PostgreSQL server.

    The server is found by the ``postmaster.pid`` in its data directory, so a server one
    command started can be used and stopped by the next. No method takes the lock of
    `held`; a command that manages the server holds it for as long as it runs.
    """

    def __init__(self, config: PostgresConfig) -> None:
        """Describe the server; nothing is started.

        Parameters:
            config: Where it lives and how it is sized.
        """
        self.config = config
        self._process: subprocess.Popen[bytes] | None = None

    def _binary(self, name: str) -> str:
        """Return the path of one of the installation's programs.

        Parameters:
            name: The program, such as ``postgres``.

        Returns:
            Its path.
        """
        return str(self.config.basedir / 'bin' / name)

    def _environment(self) -> dict[str, str]:
        """Return the environment the installation's programs run under.

        Returns:
            This process's environment, with `PostgresConfig.library_dir` first on
            ``LD_LIBRARY_PATH``.
        """
        env = dict(os.environ)
        if self.config.library_dir is not None:
            existing = env.get('LD_LIBRARY_PATH', '')
            env['LD_LIBRARY_PATH'] = os.pathsep.join(
                part for part in (str(self.config.library_dir), existing) if part != ''
            )
        return env

    def _make_data_root(self) -> None:
        """Create the data root, readable by the account running the harness alone."""
        self.config.data_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.config.data_root.chmod(0o700)

    @contextlib.contextmanager
    def held(self) -> Iterator[None]:
        """Hold the lock that keeps two harness commands off the server at once.

        The lock file is in the data root, which is created first if it is missing and
        made private to the account running the harness either way. The lock is taken
        without waiting, and the operating system releases it when its holder exits.

        Yields:
            Nothing; the lock is held until the block exits.

        Raises:
            ServerError: If another command holds it.
        """
        self._make_data_root()
        path = self.config.lock_file
        with path.open('a', encoding='utf-8') as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ServerError(f'another harness command holds {path}') from None
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def write_config(self) -> None:
        """Render ``postgresql.conf`` and ``pg_hba.conf`` into the data directory."""
        template = PG_CONF_TEMPLATE.read_text(encoding='utf-8')
        self.config.conf_file.write_text(self.config.render_conf(template), encoding='utf-8')
        self.config.hba_file.write_text(self.config.render_hba(os_user()), encoding='utf-8')

    def initialize(self) -> None:
        """Create the data directory: UTF-8, the C locale, and a superuser named for the account.

        Data checksums are asked for, which ``initdb`` turns on by default only from
        PostgreSQL 18.

        Raises:
            ServerError: If the data directory already holds anything, or ``initdb``
                fails.
        """
        if self.config.datadir.exists() and any(self.config.datadir.iterdir()):
            raise ServerError(f'{self.config.datadir} is not empty; it is initialized already')
        self._make_data_root()
        finished = subprocess.run(  # nosec B603 - the installation's initdb, fixed arguments
            [
                self._binary('initdb'),
                f'--pgdata={self.config.datadir}',
                '--encoding=UTF8',
                '--locale=C',
                '--data-checksums',
                f'--username={os_user()}',
                '--auth-local=peer',
                '--auth-host=reject',
                '--no-instructions',
            ],
            env=self._environment(),
            capture_output=True,
            text=True,
            check=False,
        )
        if finished.returncode != 0:
            raise ServerError(f'initdb failed: {finished.stderr.strip()}')
        self.write_config()

    def pid(self) -> int | None:
        """Return the running postmaster's process id, from its pid file.

        Returns:
            The id, or None when no server of this data directory is running.
        """
        try:
            # The postmaster removes the file as it exits, at any moment.
            lines = self.config.pid_file.read_text(encoding='utf-8').splitlines()
        except FileNotFoundError:
            return None
        if len(lines) == 0 or not lines[0].strip().isdigit():
            return None
        pid = int(lines[0])
        return pid if pid_alive(pid) else None

    def is_running(self) -> bool:
        """Return whether the server answers on its socket.

        Returns:
            True when a connection succeeds.
        """
        if self.pid() is None:
            return False
        try:
            self.connect().close()
        except psycopg.Error:
            return False
        return True

    def scope_memory(self) -> ScopeMemory | None:
        """Read the memory accounting of the cgroup the postmaster runs in.

        Returns:
            The accounting, or None when the server is not running.
        """
        pid = self.pid()
        cgroup = None if pid is None else process_cgroup(pid)
        return None if cgroup is None else scope_memory(cgroup)

    def held_to_budget(self) -> ScopeMemory:
        """Read the running server's scope and check that it holds the server to the budget.

        Returns:
            The scope's accounting.

        Raises:
            ServerError: If the server is not running, or its cgroup is not the scope
                ``scope_unit`` names, with the budget as ``memory.max`` and no swap.
        """
        memory = self.scope_memory()
        if memory is None:
            raise ServerError(f'no PostgreSQL server of {self.config.datadir} is running')
        check_scope(memory, self.config.memory_budget_bytes, self.config.scope_unit)
        return memory

    def start(self) -> ScopeMemory:
        """Start the server in its memory scope, wait until it answers, and check the scope.

        The postmaster is started by ``systemd-run --user --scope`` with ``MemoryMax`` set
        to the budget and ``MemorySwapMax`` to zero
        (`benchmarks.memory_scope.scope_command`), so it and every process it starts are
        held to the budget, with the page cache they read into; a page that was cached
        before the scope started is not charged to it (`cold_restart` evicts the data
        directory first). A scope of the same name that systemd
        has not yet collected is waited for first.

        Returns:
            The scope's accounting, read from the running postmaster's cgroup.

        Raises:
            ServerError: If the data directory was never initialized, a server is
                already running, it does not come up, or it is not held to the budget,
                in which case it is stopped first.
        """
        if not (self.config.datadir / 'PG_VERSION').is_file():
            raise ServerError(
                f'{self.config.datadir} is not initialized: run '
                '`python -m benchmarks.pg_server init` once'
            )
        if self.pid() is not None:
            raise ServerError(f'a server is already running from {self.config.datadir}')
        self.write_config()
        wait_for_unit_gone(self.config.scope_unit)
        command = scope_command(
            self.config.scope_unit,
            self.config.memory_budget_bytes,
            [self._binary('postgres'), '-D', str(self.config.datadir)],
        )
        with self.config.log_file.open('ab') as log:
            self._process = subprocess.Popen(  # nosec B603 - systemd-run and the installation's postgres
                command,
                stdout=log,
                stderr=log,
                stdin=subprocess.DEVNULL,
                env=self._environment(),
                start_new_session=True,
            )
        process = self._process

        def answering() -> bool:
            """Return whether the server accepts a connection, failing if it died."""
            if process.poll() is not None:
                raise ServerError(
                    f'postgres exited {process.returncode}; see {self.config.log_file}'
                )
            return self.config.socket.exists() and self.is_running()

        try:
            wait_for(answering, START_TIMEOUT_S, 'postgres to accept connections')
            memory = self.held_to_budget()
        except ServerError:
            # This process started it, whatever cgroup it ended up in, so it is shut down
            # without the ownership check `stop` makes: no server is left up that never
            # answered, or that answered outside its budget.
            self._shut_down()
            raise
        return memory

    def _require_owned(self, pid: int) -> None:
        """Refuse to stop a postmaster the harness did not start.

        Parameters:
            pid: The postmaster of this data directory.

        Raises:
            ServerError: If it does not run in the harness's scope. One that has exited
                meanwhile is nobody's to stop, and passes.
        """
        cgroup = process_cgroup(pid)
        if cgroup is not None and not in_scope(cgroup, self.config.scope_unit):
            raise ServerError(
                f'the server of {self.config.datadir} (pid {pid}) runs in {cgroup}, not in '
                f'{self.config.scope_unit}.scope: the harness did not start it, and leaves it '
                'alone'
            )

    def stop(self) -> None:
        """Shut the server down (``pg_ctl``'s fast mode) and wait for it to exit.

        Raises:
            ServerError: If the running server is not one the harness started, the
                shutdown fails, or the process outlives the timeout.
        """
        pid = self.pid()
        if pid is not None:
            self._require_owned(pid)
        self._shut_down()

    def _shut_down(self) -> None:
        """Shut down this data directory's server, or the one this object started.

        A postmaster that exits between the check for it and the shutdown is stopped all
        the same: ``pg_ctl``'s failure then is not reported.

        Raises:
            ServerError: If the shutdown fails while the postmaster still runs, or the
                process outlives the timeout.
        """
        pid = self.pid()
        if pid is None:
            process = self._process
            if process is not None and process.poll() is None:
                # Started here but not yet answering, and perhaps with no pid file yet:
                # SIGINT is the postmaster's own fast shutdown.
                process.send_signal(signal.SIGINT)
                process.wait(timeout=STOP_TIMEOUT_S)
            self._process = None
            return
        finished = subprocess.run(  # nosec B603 - the installation's pg_ctl, fixed arguments
            [
                self._binary('pg_ctl'),
                'stop',
                f'--pgdata={self.config.datadir}',
                '--mode=fast',
                '--wait',
                f'--timeout={int(STOP_TIMEOUT_S)}',
                '--silent',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if finished.returncode != 0 and pid_alive(pid):
            raise ServerError(f'pg_ctl stop failed: {finished.stderr.strip()}')
        if self._process is not None:
            self._process.wait(timeout=STOP_TIMEOUT_S)
            self._process = None
        wait_for(lambda: not pid_alive(pid), STOP_TIMEOUT_S, 'postgres to exit')

    def cold_restart(self) -> ColdStart:
        """Stop the server, evict its data directory from the page cache, and start it.

        Returns:
            The data directory's page-cache residency once stopped and once evicted.

        Raises:
            ServerError: As `stop` and `start` raise.
        """
        self.stop()
        before = page_residency(self.config.datadir)
        evict_page_cache(self.config.datadir)
        after = page_residency(self.config.datadir)
        self.start()
        return ColdStart(before=before, after=after)

    @contextlib.contextmanager
    def running(self) -> Iterator[PostgresServer]:
        """Use the server, starting it first if it is down and stopping it again after.

        Yields:
            This server, answering.
        """
        started_here = not self.is_running()
        try:
            if started_here:
                self.start()
            yield self
        finally:
            if started_here:
                self.stop()

    def connect(self, database: str = MAINTENANCE_DATABASE) -> psycopg.Connection[TupleRow]:
        """Open a connection to this server through its socket, in autocommit mode.

        Every parameter that chooses the server, the account, the database or the
        session's options is given, empty where it is unused, so no ``PG*`` environment
        variable fills it in: ``hostaddr`` would otherwise send the connection over TCP.
        Any other libpq variable set that the connection would take something from
        (`inherited_environment`) is refused before anything is connected. The server is
        then shown to be this one: its ``data_directory`` must be the configured one.

        Parameters:
            database: The database to connect to.

        Returns:
            A psycopg connection, as the account running the harness.

        Raises:
            ServerError: If the environment sets a libpq variable the connection would
                take something from, naming each; or if the server answering is not the
                one of this data directory, the connection closed first.
        """
        parameters: dict[str, Any] = {
            'host': str(self.config.socket_dir),
            'hostaddr': '',
            'port': PORT,
            'user': os_user(),
            'dbname': database,
            'options': '',
        }
        inherited = inherited_environment(parameters)
        if len(inherited) > 0:
            raise ServerError(
                f'the environment sets {", ".join(inherited)}, which a connection to the '
                'harness server would take from it: unset them to run the harness'
            )
        connection = psycopg.connect(**parameters, autocommit=True)
        try:
            row = connection.execute('SHOW data_directory').fetchone()
            served = None if row is None else Path(str(row[0]))
            if served is None or served.resolve() != self.config.datadir.resolve():
                raise ServerError(
                    f'the server answering on {self.config.socket_dir} serves {served}, '
                    f'not {self.config.datadir}'
                )
        except BaseException:
            connection.close()
            raise
        return connection


#: The server settings every result records.
RECORDED_SETTINGS = (
    'shared_buffers',
    'effective_cache_size',
    'work_mem',
    'maintenance_work_mem',
    'max_wal_size',
    'wal_level',
    'max_wal_senders',
    'fsync',
    'synchronous_commit',
    'full_page_writes',
    'data_checksums',
    'random_page_cost',
    'effective_io_concurrency',
    'maintenance_io_concurrency',
    'io_method',
    'io_min_workers',
    'io_max_workers',
    'max_worker_processes',
    'max_parallel_workers',
    'max_parallel_workers_per_gather',
    'max_parallel_maintenance_workers',
    'jit',
    'autovacuum',
    'huge_pages',
    'huge_pages_status',
    'max_connections',
    'server_encoding',
)


def server_environment(server: PostgresServer) -> dict[str, Any]:
    """Return the facts about the owned server every result records.

    Parameters:
        server: The owned server, running.

    Returns:
        Its brand, version, ownership, the settings in `RECORDED_SETTINGS` as the server
        shows them, the filesystem its data directory is on, the memory budget it was
        sized from, and the ``memory.max`` of the scope it runs in.

    Raises:
        ServerError: If the server is not running.
    """
    memory = server.scope_memory()
    if memory is None:
        raise ServerError('the owned PostgreSQL server is not running')
    with server.connect() as connection:
        version = connection.execute('SHOW server_version').fetchall()[0][0]
        rows = connection.execute(
            'SELECT name, current_setting(name) FROM pg_settings WHERE name = ANY(%s)',
            [list(RECORDED_SETTINGS)],
        ).fetchall()
    return {
        'brand': 'postgresql',
        'server_version': str(version),
        'server_owned': True,
        'server_settings': {str(name): str(value) for name, value in rows},
        'datadir_fstype': filesystem_type(server.config.datadir),
        'server_memory_budget_bytes': server.config.memory_budget_bytes,
        'server_scope_memory_max_bytes': memory.memory_max,
    }


def _status_lines(server: PostgresServer) -> list[str]:
    """Describe the server for the command's output.

    Parameters:
        server: The owned server.

    Returns:
        The installation and data root, then whether it runs and, when it does, its
        scope's limit, current use and peak.
    """
    config = server.config
    lines = [f'postgres from {config.basedir}', f'  data root {config.data_root}']
    pid = server.pid()
    if pid is None:
        return [*lines, '  not running']
    memory = server.scope_memory()
    lines.append(f'  running, pid {pid}')
    if memory is not None:
        lines += [
            f'  cgroup {memory.cgroup}',
            f'  memory.max {memory.memory_max}, memory.swap.max {memory.swap_max}',
            f'  memory.current {memory.current}, memory.peak {memory.peak}',
        ]
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    """Initialize, start, stop, cold-restart or report on the owned PostgreSQL server.

    Parameters:
        argv: The arguments, or None for the command line's.

    Returns:
        The exit status: 1 when the server refused or failed the action, whose reason
        goes to standard error, otherwise 0.
    """
    parser = argparse.ArgumentParser(
        prog='python -m benchmarks.pg_server',
        description='Manage the harness-owned PostgreSQL server named in scenarios/server.toml.',
    )
    parser.add_argument('action', choices=['init', 'start', 'stop', 'status', 'cold-restart'])
    parser.add_argument(
        '--memory-budget-gb',
        type=float,
        default=None,
        help="the budget to size and limit the server by, instead of [mysql]'s "
        'memory_budget_gb in server.toml',
    )
    parser.add_argument(
        '--server-file',
        type=Path,
        default=SERVER_TOML,
        help='a file in the form of server.toml to read the server from, in place of '
        'scenarios/server.toml, for a second PostgreSQL installation',
    )
    args = parser.parse_args(argv)
    output = []
    try:
        config = load_postgres_config(
            path=args.server_file.expanduser(), memory_budget_gb=args.memory_budget_gb
        )
        server = PostgresServer(config)
        if args.action != 'status':
            with server.held():
                if args.action == 'init':
                    server.initialize()
                elif args.action == 'start':
                    server.start()
                elif args.action == 'stop':
                    server.stop()
                else:
                    cold = server.cold_restart()
                    output.append(
                        f'cold restart: {cold.before.cached_pages} of {cold.before.pages} '
                        f'pages cached once stopped, {cold.after.cached_pages} once evicted '
                        f'({cold.after.files} files)'
                    )
    except ServerError as error:
        sys.stderr.write(f'{parser.prog} {args.action}: {error}\n')
        return 1
    sys.stdout.write('\n'.join([*_status_lines(server), *output]) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
