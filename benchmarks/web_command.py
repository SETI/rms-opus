"""What a ``bench_web`` command does around its runs.

The deploy steps a side's runs simulate (`deploy_steps`), the cold states its passes
reset to (`cold_states`), the schema it serves (`side_schema`), the options its brand
refuses (`brand_refusals`), the PostgreSQL server and schema a run on that brand serves
(`postgres_web`), what it takes of the server it serves from (`hold_served_server`), the
connections it needs there (`require_connection_room`) and what it records of it
(`served_server_facts`), and the loop that makes and records its runs (`make_runs`), on a
PostgreSQL copy with the copy's rows saved before them and put back after
(`make_runs_on_copy`), whichever the schema served takes (`make_served_runs`).
`benchmarks.bench_web` reads the command line and puts these together.
"""

from __future__ import annotations

import contextlib
import dataclasses
import signal
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from benchmarks import pg_server, web_postgresql
from benchmarks.app_servers import ServerError
from benchmarks.bench_server import (
    MY_CNF_TEMPLATE,
    MysqlServer,
    query,
    require_sized_pool,
    server_environment,
)
from benchmarks.brand_copy import DEFAULT_DATABASE, CopyError, read_verified_copy
from benchmarks.brand_probe import load_cold_start_limits
from benchmarks.import_scenarios import holdings_for
from benchmarks.pg_server import PG_CONF_TEMPLATE, PostgresServer, load_postgres_config
from benchmarks.results import BRANDS, RESULTS_DIR, Label, append_runs, load_result
from benchmarks.sides import SideError, Spelling
from benchmarks.web_import_steps import drop_promotion_source, prepare_promotion
from benchmarks.web_pg_served import schema_state
from benchmarks.web_postgresql import PostgresWeb
from benchmarks.web_requests import WebRunError
from benchmarks.web_scenarios import APP_COLD, COLD_STATES

if TYPE_CHECKING:
    import argparse
    from collections.abc import Iterator
    from pathlib import Path
    from types import FrameType

    from benchmarks.bench_web import WebBench


#: The connections the harness holds open on the owned server beside a web run's request
#: slots: its own, and the side's import or management command that resets the search
#: tables or warms the landing page.
HARNESS_CONNECTIONS = 2

#: The signals that end a command on a copy through its cleanup rather than at once.
CLEANUP_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


def require_connection_room(bench: WebBench) -> int:
    """Refuse a web run whose request slots the server could not all connect.

    Each request slot -- each thread of each gunicorn worker -- keeps the database
    connection its first request opened, so every slot may hold one at once, beside the
    harness's own (`HARNESS_CONNECTIONS`). A server that refused one would fail requests
    that a larger ``max_connections`` would have served, and a thread sweep would time the
    refusals.

    Parameters:
        bench: The bench, connected to the server it serves from.

    Returns:
        The server's ``max_connections``.

    Raises:
        ServerError: If ``max_connections`` does not exceed the slots plus the harness's
            own connections, naming the template of the server's configuration to raise
            it in.
    """
    slots = bench.gunicorn.workers * bench.gunicorn.threads
    if bench.postgres is None:
        limit = int(query(bench.connection, 'SELECT @@GLOBAL.max_connections')[0][0])
        template = MY_CNF_TEMPLATE.name
    else:
        limit = bench.postgres.connection_limit(bench.connection)
        template = PG_CONF_TEMPLATE.name
    if limit <= slots + HARNESS_CONNECTIONS:
        raise ServerError(
            f"the server's max_connections is {limit}, which does not exceed the {slots} "
            f"request slots and the harness's {HARNESS_CONNECTIONS} connections; raise it "
            f"in the owned server's {template} or ask for fewer slots"
        )
    return limit


@dataclass(frozen=True)
class DeploySteps:
    """The steps of a deploy a side's web runs simulate.

    Attributes:
        warm_states: The cold states whose resets end with the side's ``warm_search``.
        promotion_carts: The cart rows each run's timed promotion carries over, or None
            for no promotion.
        skipped: The steps asked for that the side does not have, by name.
    """

    warm_states: frozenset[str]
    promotion_carts: int | None
    skipped: tuple[str, ...]

    def environment(self) -> dict[str, Any]:
        """Return the result environment's entries for what the side runs.

        Returns:
            ``warm_states``, the states that warm (none on a side without the command),
            and ``promotion_carts``, the cart rows each promotion carries over (None on a
            side without the option); the steps skipped are recorded beside them.
        """
        return {'warm_states': sorted(self.warm_states), 'promotion_carts': self.promotion_carts}


def deploy_steps(
    warm_states: frozenset[str],
    promotion_carts: int | None,
    *,
    has_warm_search: bool,
    spelling: Spelling,
) -> DeploySteps:
    """Choose which of the deploy steps asked for a side runs.

    Parameters:
        warm_states: The cold states asked to warm.
        promotion_carts: The cart rows asked for in a timed promotion, or None.
        has_warm_search: Whether the side has ``opus_manage warm_search``.
        spelling: The side's import options, which name its carry-over, if any.

    Returns:
        What the side runs: no warm-up without the command and no promotion without the
        option, each then named among the skipped steps, ``warm_search`` and
        ``carry_over_sessions``.
    """
    skipped = []
    if len(warm_states) > 0 and not has_warm_search:
        skipped.append('warm_search')
        warm_states = frozenset()
    if promotion_carts is not None and spelling.carry_over is None:
        skipped.append('carry_over_sessions')
        promotion_carts = None
    return DeploySteps(warm_states, promotion_carts, tuple(skipped))


def hold_server(server: MysqlServer, *, app_cold_only: bool) -> contextlib.ExitStack:
    """Take what a command's web runs need of the owned MySQL server.

    The server's web-runs lock is held shared (`MysqlServer.web_runs_held`), so no
    generation switch runs meanwhile. A command making every pass is the server's user:
    it starts the server if it is down, and stops it on exit if so; and since its db-cold
    passes restart the server after its environment is recorded, a running server must
    have the buffer pool those restarts give it (`require_sized_pool`). An app-cold-only
    command shares the server with another process, an incremental update say, so it
    needs the server running already and never stops or restarts it, since that would
    stop that process's work.

    Parameters:
        server: The owned server.
        app_cold_only: Whether the command makes only the app-cold pass.

    Returns:
        A stack that releases what was taken when it closes.

    Raises:
        ServerError: If an app-cold-only command finds the server down, a generation
            switch holds the lock, the server cannot be started, or a command making
            every pass finds a buffer pool its restarts would change.
    """
    if app_cold_only and not server.is_running():
        raise ServerError(
            'the owned MySQL server is not running: start it with '
            '`python -m benchmarks.bench_server start`; with --app-cold-only this command '
            'never starts or stops it'
        )
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(server.web_runs_held(exclusive=False))
        if not app_cold_only:
            stack.enter_context(server.running())
            require_sized_pool(server)
    except BaseException:
        stack.close()
        raise
    return stack


def cold_states(*, app_cold_only: bool) -> tuple[str, ...]:
    """Return the cold states a run's passes reset to.

    Parameters:
        app_cold_only: Whether to leave out the db-cold pass, the only one that restarts
            the MySQL server.

    Returns:
        Every state of `COLD_STATES`, in order, or `APP_COLD` alone.
    """
    return (APP_COLD,) if app_cold_only else COLD_STATES


def side_schema(
    label: Label, override: str | None, *, import_database: str | None = None
) -> tuple[str, tuple[Path, Path]]:
    """Find the schema a side's web runs serve, and the holdings they are given.

    The holdings come from the scale, never from a result file
    (`benchmarks.import_scenarios.holdings_for`).

    Parameters:
        label: The side's label. The MySQL result file of its date, change, side, scale
            and session names the schema its import built; a PostgreSQL copy of that
            schema has its name.
        override: A schema to use instead, or None.
        import_database: For a PostgreSQL schema an import built, the database it was
            built in: the label's PostgreSQL result file then names the schema, and must
            record that database. None to read the MySQL result file.

    Returns:
        The schema, and the PDS3 and PDS4 holdings roots.

    Raises:
        WebRunError: If no schema is named and the label has no result file of the
            brand read, or one whose environment names no schema an import built or
            reused (a file of web runs alone records only the schema they served), or,
            on PostgreSQL, one whose import was into another database.
    """
    schema = override
    if schema is None:
        brand = BRANDS[0] if import_database is None else web_postgresql.BRAND
        path = RESULTS_DIR / dataclasses.replace(label, brand=brand).file_name
        if not path.exists():
            raise WebRunError(f'{path} does not exist: run bench_import for this label first')
        environment = load_result(path)['environment']
        recorded = environment.get('schema')
        if recorded is None:
            raise WebRunError(
                f"{path} records no import, so names no schema of the side's import: "
                'run bench_import for this label first, or name the schema with --schema'
            )
        if import_database is not None and environment.get('database') != import_database:
            raise WebRunError(
                f'{path} records an import into database {environment.get("database")}, '
                f'not {import_database}: name the database it was built in with --database'
            )
        schema = str(recorded)
    return schema, holdings_for(label)


def brand_refusals(args: argparse.Namespace) -> list[str]:
    """Name the options a run's brand refuses.

    Parameters:
        args: The command line.

    Returns:
        One sentence per refused option: on PostgreSQL ``--promotion-carts`` and
        ``--app-cold-only`` (`benchmarks.web_postgresql.NOT_APPLICABLE` says why) and
        ``--memory-scope``, which that server always runs in, and a missing ``--database``
        where no ``--copy`` is given, since a schema an import built is served from the
        database it was built in; on MySQL ``--database`` and ``--copy``.
    """
    if args.brand == BRANDS[0]:
        refused = []
        if args.database is not None:
            refused.append('--database names a PostgreSQL database; a MySQL run serves --schema')
        if args.copy is not None:
            refused.append('--copy names the dump directory of a PostgreSQL copy')
        return refused
    refused = []
    if args.copy is None and args.database is None:
        refused.append(
            '--brand postgresql serves a schema an import built in the database --database '
            'names, or with --copy DIR a copy whose dump directory holds its verification by '
            'python -m benchmarks.brand_copy verify: give --database NAME'
        )
    for option, given, reason in (
        ('--promotion-carts', args.promotion_carts is not None, 'promotion_carts'),
        ('--app-cold-only', args.app_cold_only, 'app_cold_only'),
    ):
        if given:
            refused.append(
                f'{option} is not run on PostgreSQL: {web_postgresql.NOT_APPLICABLE[reason]}'
            )
    if args.memory_scope:
        refused.append(
            '--memory-scope is for MySQL: the PostgreSQL server always runs in its memory scope'
        )
    return refused


def served_server_facts(bench: WebBench, server: MysqlServer) -> dict[str, Any]:
    """Return the result environment's entries for the server a command's runs serve from.

    Parameters:
        bench: The bench, connected.
        server: The owned MySQL server.

    Returns:
        On MySQL what `benchmarks.bench_server.server_environment` records, with the
        schema served (``served_schema``) and, for a server held to its scope, the
        scope's ``memory.max`` (``server_scope_memory_max_bytes``).
        On PostgreSQL what `benchmarks.pg_server.server_environment` records, with what
        `benchmarks.web_postgresql.PostgresWeb.environment` records of the schema and,
        as ``served_schema_state``, its tables' physical state as the command found it
        (`benchmarks.web_pg_served.schema_state`), which no comparison holds runs to.
        Either way ``web_measurement`` names the scope's ``memory.max``, the schema
        served, its origin and database, the copy and the memory budget, each None where
        there is none, so that runs held to another scope or budget, or serving another
        schema, or a copy where another served one an import built, are refused a place
        in the same file.

    Raises:
        ServerError: If a server that should be held to its scope is not, or the schema
            is not of the kind served
            (`benchmarks.web_postgresql.PostgresWeb.require_served_schema`).
    """
    if bench.postgres is not None:
        copy = bench.postgres.require_served_schema(bench.connection)
        facts = {
            **pg_server.server_environment(bench.postgres.server),
            **bench.postgres.environment(copy),
            'served_schema_state': schema_state(bench.connection, bench.schema),
        }
    else:
        facts = server_environment(server)
        facts['served_schema'] = bench.schema
        if server.memory_scope:
            facts['server_scope_memory_max_bytes'] = server.held_to_budget().memory_max
    facts['web_measurement'] = {
        key: facts.get(key)
        for key in (
            'server_scope_memory_max_bytes',
            'served_schema',
            'served_origin',
            'served_database',
            'copy',
            'server_memory_budget_bytes',
        )
    }
    return facts


def hold_served_server(
    server: MysqlServer, postgres: PostgresWeb | None, *, app_cold_only: bool
) -> contextlib.ExitStack:
    """Take what a command's web runs need of the server they serve from.

    Parameters:
        server: The owned MySQL server.
        postgres: The PostgreSQL server and schema the runs serve, or None for MySQL.
        app_cold_only: Whether the command makes only the app-cold pass (MySQL alone).

    Returns:
        What `hold_server` returns on MySQL, and on PostgreSQL what
        `benchmarks.web_postgresql.PostgresWeb.hold` returns.

    Raises:
        ServerError: As those raise, and for a MySQL server held to its scope, while any
            PostgreSQL server of this account runs
            (`benchmarks.web_postgresql.require_no_other_postmaster`).
    """
    if postgres is not None:
        return postgres.hold(server)
    if server.memory_scope:
        web_postgresql.require_no_other_postmaster(None)
    return hold_server(server, app_cold_only=app_cold_only)


def make_runs(bench: WebBench, environment: dict[str, Any], steps: DeploySteps, count: int) -> None:
    """Make a command's runs and record each as it finishes.

    The served schema's version row is stamped first; memcached runs for as long as the
    runs do, and gunicorn is stopped and any promotion source dropped however they end.

    Parameters:
        bench: The bench.
        environment: The result environment's entries measured so far; the
            application's cache and isolation settings are added.
        steps: The deploy steps the side runs.
        count: The runs to make.

    Raises:
        WebRunError: If a run fails, or the side or a server does.
    """
    bench.stamp_schema_version()
    try:
        bench.memcached.start()
        settings = bench.application_settings()
        environment.update(
            {
                'cache_backend': settings['cache_backend'],
                'cache_location': settings['cache_location'],
                'cache_middleware_seconds': settings['cache_middleware_seconds'],
                'isolation_level': settings['isolation_level'],
                'memcached_limit_maxbytes': int(bench.memcached.stats()['limit_maxbytes']),
            }
        )
        if steps.promotion_carts is not None:
            environment['promotion_cart_rows'] = prepare_promotion(bench, steps.promotion_carts)
        for position in range(count):
            run = bench.one_run()
            path = append_runs(bench.label, environment, [run])
            sys.stdout.write(f'web run {position + 1} of {count} recorded in {path}\n')
    except (SideError, ServerError) as err:
        raise WebRunError(str(err)) from err
    finally:
        bench.gunicorn.stop()
        bench.memcached.stop()
        drop_promotion_source(bench)


def make_runs_on_copy(
    bench: WebBench, environment: dict[str, Any], steps: DeploySteps, count: int
) -> None:
    """Make a command's runs on a PostgreSQL copy, which ends holding the rows it held.

    Rows a command that did not finish left saved are put back first, then the copy's
    rows are saved (`benchmarks.web_pg_served.SavedRows.save_rows`), the runs are made
    (`make_runs`), and the saved rows are put back however the runs end: by a failure,
    an interrupt, or a termination or hang-up signal (`signals_as_exit`).

    Parameters:
        bench: The bench, on a PostgreSQL copy.
        environment: As `make_runs` takes it.
        steps: The deploy steps the side runs.
        count: The runs to make.

    Raises:
        WebRunError: As `make_runs` raises, or naming the schema holding the saved rows
            when they could not be put back.
    """
    assert bench.postgres is not None
    saved = bench.postgres.saved
    assert saved is not None
    try:
        if saved.drop_leftover(bench.connection):
            sys.stdout.write(
                f'put back the rows schema {saved.saved_schema} held for the copy '
                f'{saved.schema}, saved by a web run that did not finish\n'
            )
    except ServerError as err:
        raise WebRunError(str(err)) from err
    with signals_as_exit():
        try:
            saved.save_rows(bench.connection)
        except ServerError as err:
            raise WebRunError(str(err)) from err
        try:
            make_runs(bench, environment, steps, count)
        finally:
            try:
                saved.restore_rows(bench.connection)
            except ServerError as err:
                raise WebRunError(str(err)) from err


def make_served_runs(
    bench: WebBench, environment: dict[str, Any], steps: DeploySteps, count: int
) -> None:
    """Make a command's runs on the schema it serves.

    Parameters:
        bench: The bench.
        environment: As `make_runs` takes it.
        steps: The deploy steps the side runs.
        count: The runs to make.

    Raises:
        WebRunError: As `make_runs` and `make_runs_on_copy` raise.
    """
    if bench.postgres is None or bench.postgres.saved is None:
        make_runs(bench, environment, steps, count)
    else:
        make_runs_on_copy(bench, environment, steps, count)


def postgres_web(args: argparse.Namespace, schema: str) -> PostgresWeb:
    """Describe the PostgreSQL server and schema a PostgreSQL run serves.

    Parameters:
        args: The command line, whose ``--server-file`` names the server, whose
            ``--database`` the schema's database (``DEFAULT_DATABASE`` for a copy when
            none is given), and whose ``--copy``, when given, the dump directory holding
            the verification of the copy served; without ``--copy`` the schema served is
            one an import built.
        schema: The schema.

    Returns:
        The server and schema; nothing is connected.

    Raises:
        ServerError: If the server file cannot be read or used; or, for a copy, if the
            dump directory holds no clean verification of the database
            (`benchmarks.brand_copy.read_verified_copy`) or one of another schema, or the
            schema's saved name would be cut short.
    """
    database = DEFAULT_DATABASE if args.database is None else args.database
    try:
        config = load_postgres_config(path=args.server_file)
    except OSError as err:
        raise ServerError(f'cannot read the server file {args.server_file}: {err}') from err
    verified = None
    if args.copy is not None:
        try:
            verified = read_verified_copy(args.copy, database)
        except CopyError as err:
            raise ServerError(str(err)) from err
        if verified.source_schema != schema:
            raise ServerError(
                f'the verification in {args.copy} is of a copy of schema '
                f'{verified.source_schema}, not of {schema}, the schema served'
            )
    return PostgresWeb(
        PostgresServer(config),
        database=database,
        schema=schema,
        cold_start_limit=web_postgresql.cold_start_limit(load_cold_start_limits()),
        verified=verified,
    )


@contextlib.contextmanager
def signals_as_exit() -> Iterator[None]:
    """Make each of `CLEANUP_SIGNALS` raise `SystemExit` while the block runs.

    Either signal's default action ends the process at once, which would leave a copy's
    saved rows where only the next command on the copy puts them back; raised instead,
    it runs the block's ``finally`` clauses as an interrupt does. The handlers the
    process had are put back when the block ends.

    Yields:
        Nothing; the block runs with the handlers in place.
    """

    def leave(number: int, _frame: FrameType | None) -> None:
        """Raise `SystemExit`, naming the signal."""
        raise SystemExit(f'stopped by {signal.Signals(number).name}')

    previous = {number: signal.signal(number, leave) for number in CLEANUP_SIGNALS}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
