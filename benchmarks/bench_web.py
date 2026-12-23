"""Time web scenarios against a gunicorn the harness starts, in three cache states.

One **run** is two passes over ``web.toml``'s scenarios. In the **db-cold** pass every
scenario is preceded by the db-cold reset: the search tables emptied with the side's own
reset option, the application stopped, the database server restarted (an exact cold
start, since it runs with ``O_DIRECT`` and no buffer pool dump), the application started,
and the harness's memcached restarted last. In the **app-cold** pass every scenario is
preceded by the app-cold reset (the same, without the database restart) and is then
issued twice: the first time recorded as app-cold, the second as **warm**.

The application is started without a request: the harness waits until every worker has
loaded it, its URLconf included (`benchmarks.gunicorn_hooks`), because a request would
fill the caches the reset has just emptied, and memcached is restarted after that so it
starts every scenario empty. Every worker therefore starts a cold scenario having served
nothing, which the harness checks in the served log before issuing the scenario.

gunicorn hands each connection to whichever worker accepts it, so a scenario issued
twice in succession does not reach the same workers twice, and a worker meeting a
request for the first time pays its own first-use costs. Before the warm repetition the
harness therefore **warms every worker**: it reissues the scenario's requests, with the
scenario's cookies, as many at a time as the server has request slots (so that no one
worker can take them all), until the served log shows that every worker has served
every one of them, and refuses the run if
`benchmarks.web_requests.WARMUP_MAX_ROUNDS` rounds do not get there.
The concurrency scenario's users' requests are warmed the same way.

Before anything is measured the harness asks the side's settings, in the same
environment, which cache backend they chose, and **refuses to run** on Django's
local-memory fallback; after each run it refuses the run if memcached served nothing.

**After a deploy.** ``web.toml``'s ``[warm]`` table and the ``--warm`` option name cold
states to warm. Each such state's reset ends with the side's ``opus_manage
warm_search``, as a deploy does once its workers start, so the state shows what a
visitor meets after a deploy. The warm-up's wall-clock goes in the run's details. With
``--promotion-carts N`` each run first times a promotion's window, from the
application's stop until it has started again: the side's ``opus_import
--carry-over-sessions-from`` from a schema holding N planted cart rows into the served
schema, then memcached's restart. The served schema's own sessions and cart rows are
saved before the window and put back after it, so every run starts from the same tables.
The harness drops only a schema it made itself, and never one that still holds saved rows
it has not put back: the next promotion puts them back first. A side without the command
or the option skips the step, and the result names it among its skipped steps.

**Beside another process.** ``--app-cold-only`` makes each run the app-cold pass alone,
with its warm repetitions, against a MySQL server already running, which the command
never starts, restarts or stops, so another process can use the server meanwhile: an
incremental update importing into the served schema (`benchmarks.bench_generation`), say.
Every command holds the server's web-runs lock shared while it runs, and a generation
switch holds it exclusive (`benchmarks.bench_server.MysqlServer.web_runs_held`), so a
switch never empties the tables a web run is measuring.

**On PostgreSQL.** ``--brand postgresql`` serves a copy of the MySQL import, loaded into
the harness's PostgreSQL server in the application layout, from the database
``--database`` names, under the result label of that brand. The scenarios, both passes,
the worker warm-up and every check on a scenario are the same; the copy's search tables
are emptied by the harness, each db-cold reset is the server's cold restart checked
against ``scenarios/brand_probe.toml``'s limit, the rows the runs write are put back when
the command ends, and what only MySQL records is left out and named in the result
(`benchmarks.web_postgresql`). ``--copy`` names the copy's dump directory, whose clean
verification of the database (``python -m benchmarks.brand_copy verify``) the copy served
must still be, on this server. The command refuses ``--promotion-carts`` and
``--app-cold-only`` there, and refuses to run while the harness's MySQL server runs.
``--server-file`` names a file of ``server.toml``'s form to read the PostgreSQL server
from, a second installation's, and every step on PostgreSQL goes to that server.
``--memory-scope`` holds a MySQL run to the same terms: its server in its memory scope,
the PostgreSQL server stopped. Either way each run records the largest ``memory.peak``
its server's scope reached, and ``benchmarks.compare --brands`` sets sessions of the two
brands side by side (`benchmarks.web_brands`).

**A thread sweep.** ``--threads``, ``--users`` and ``--concurrency-only`` replace
``web.toml``'s threads per worker and concurrent users, and drop its sequential
scenarios (`benchmarks.web_scenarios.with_overrides`); the environment records all three,
and ``benchmarks.compare --sweep`` sets one session per thread count side by side. Every
request slot keeps a database connection, so the command refuses a server whose
``max_connections`` could not hold them all (`benchmarks.web_command.require_connection_room`).

This module holds `WebBench`, which resets the servers and times the scenarios, and the
command line. The requests and their checks are `benchmarks.web_requests`'s, the side's
import steps and the promotion `benchmarks.web_import_steps`'s, and what a command does
around its runs `benchmarks.web_command`'s.

Example, one side's web runs at fixture scale against the schema its import built::

    python -m benchmarks.bench_web --scale fixture --side before --pr PR-nn \\
        --session a --python venv-head/bin/python --repo-root .
"""

from __future__ import annotations

import argparse
import contextlib
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchmarks import web_postgresql
from benchmarks.app_servers import GunicornServer, MemcachedServer, ServerError
from benchmarks.bench_server import (
    SCHEMA_ROW_READY_STATE,
    SERVER_TOML,
    MysqlServer,
    counter_deltas,
    global_status,
    load_server_config,
    query,
    reexec_with_socket,
)
from benchmarks.brand_copy import DEFAULT_DATABASE, CopyError, read_verified_copy
from benchmarks.brand_probe import load_cold_start_limits
from benchmarks.memory_scope import ScopeMemory, ScopePeak
from benchmarks.monitor import read_kb
from benchmarks.opus_config_file import MYSQL_SECTION, write_opus_config
from benchmarks.pg_server import PostgresServer, load_postgres_config
from benchmarks.results import (
    BRANDS,
    SCALES,
    SIDES,
    Label,
    host_environment,
    make_label,
    new_run,
    p95,
    scenario_hash,
)
from benchmarks.sides import Side, Spelling, measured_side, require_no_pythonpath
from benchmarks.web_command import (
    brand_refusals,
    cold_states,
    deploy_steps,
    hold_served_server,
    make_runs,
    make_runs_on_copy,
    require_connection_room,
    served_server_facts,
    side_schema,
)
from benchmarks.web_import_steps import reset_search_tables, stamp_schema_version, time_promotion
from benchmarks.web_postgresql import PostgresWeb
from benchmarks.web_requests import (
    Client,
    WebRunError,
    issue_concurrently,
    require_clean_scenario,
    run_concurrency_half,
    run_sequence,
    warm_every_worker,
)
from benchmarks.web_scenarios import (
    APP_COLD,
    COLD_STATES,
    DB_COLD,
    Concurrency,
    Scenario,
    ScenarioError,
    WebConfig,
    load_web_config,
    with_overrides,
)
from import_tests.tools import build_run

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


#: The server counters whose movement over each scenario a web result records.
#: ``Innodb_buffer_pool_reads`` counts the reads a request waited on, and leaves out the
#: pages InnoDB's read-ahead brought in beside them, which ``Innodb_buffer_pool_read_ahead``
#: counts; ``Innodb_pages_read`` counts every page read from disk, read-ahead included.
SCENARIO_COUNTERS = (
    'Innodb_buffer_pool_reads',
    'Innodb_buffer_pool_read_ahead',
    'Innodb_pages_read',
    'Connections',
    'Sort_merge_passes',
    'Created_tmp_disk_tables',
    'Max_execution_time_exceeded',
)

#: How many statement shapes each scenario keeps, by total latency.
TOP_DIGESTS = 20

#: The part of a cache backend's class path that marks Django's local-memory fallback.
LOCMEM_MARKER = 'locmem'


def base_table_count(connection: Any, schema: str) -> int:
    """Return how many base tables a schema holds, its views left out.

    Parameters:
        connection: The harness's connection.
        schema: The schema.

    Returns:
        The count, which a per-search table changes and a view never does.
    """
    tables = query(
        connection,
        'SELECT COUNT(*) FROM information_schema.TABLES '
        "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'",
        [schema],
    )
    return int(tables[0][0])


class WebBench:
    """Runs one side's web runs against one schema."""

    def __init__(
        self,
        *,
        server: MysqlServer,
        memcached: MemcachedServer,
        side: Side,
        spelling: Spelling,
        label: Label,
        config: WebConfig,
        schema: str,
        holdings: tuple[Path, Path],
        single_worker: bool = False,
        warm_states: frozenset[str] = frozenset(),
        cold_states: tuple[str, ...] = COLD_STATES,
        postgres: PostgresWeb | None = None,
        scope_reader: Callable[[], ScopeMemory] | None = None,
    ) -> None:
        """Prepare the servers for one side; nothing is started, and nothing written.

        The side's ``OPUS_CONFIG`` is named here and written by `write_configuration`,
        which a command calls once it holds the server it serves from.

        Parameters:
            server: The owned MySQL server, running unless the run serves PostgreSQL.
            memcached: The owned memcached, not yet started.
            side: The side being measured.
            spelling: The side's spelling of the search-table reset.
            label: The result file's label.
            config: ``web.toml``.
            schema: The schema to serve.
            holdings: The PDS3 and PDS4 holdings roots the application is given.
            single_worker: Start gunicorn with one worker of one thread instead of
                ``web.toml``'s, so that every request is served by the same process and
                thread, as the query capture needs.
            warm_states: The cold states whose resets end with the side's
                ``warm_search``.
            cold_states: The cold states a run's passes reset to, in order: both, or
                ``app-cold`` alone for a run that never restarts the MySQL server.
            postgres: The PostgreSQL server and copy the run serves instead of the MySQL
                server's schema, or None to serve MySQL. Its scratch directory is then
                ``web_postgresql`` beside MySQL's ``web``.
            scope_reader: Reads the served server's memory scope, checked against its
                budget, for a run to record the largest peak the scope reached; None for
                a server outside any scope.
        """
        self.server = server
        self.memcached = memcached
        self.side = side
        self.spelling = spelling
        self.label = label
        self.config = config
        self.schema = schema
        self.postgres = postgres
        self.scope_reader = scope_reader
        self.scope: ScopePeak | None = None
        run_dir = label.scratch_dir / ('web' if postgres is None else f'web_{web_postgresql.BRAND}')
        self.config_file = run_dir / 'opus.toml'
        self._config_arguments: dict[str, Any] = {
            'schema': schema,
            'pds3_holdings': holdings[0],
            'pds4_holdings': holdings[1],
            'run_dir': run_dir,
            'cache_location': memcached.location,
            'server': MYSQL_SECTION if postgres is None else postgres.database_section(),
        }
        self.env = (
            server.client_environment(self.config_file)
            if postgres is None
            else postgres.client_environment(self.config_file)
        )
        self.errors_log = run_dir / 'logs' / build_run.ERRORS_LOG
        self.gunicorn = GunicornServer(
            python=side.python,
            repo_root=side.repo_root,
            env=self.env,
            port=config.server.port,
            workers=1 if single_worker else config.server.workers,
            threads=1 if single_worker else config.server.threads,
            log_dir=run_dir / 'gunicorn',
            app_log_file=run_dir / 'logs' / 'opus_log.txt',
            served_log=run_dir / 'gunicorn' / 'served.log',
        )
        self._connection: Any = None
        self._cache_gets = 0
        self.warm_states = warm_states
        self.cold_states = cold_states
        self.promotion_source: str | None = None
        self.restore_pending = False

    def write_configuration(self) -> None:
        """Write the side's ``OPUS_CONFIG``, which every gunicorn start reads.

        The file is the label's, so a command writes it only once it holds the server it
        serves from: on PostgreSQL that lock is exclusive, and a second command of the
        same label, refused the lock, has not replaced the file of the one running.
        """
        write_opus_config(self.config_file, **self._config_arguments)

    @property
    def connection(self) -> Any:
        """The harness's own connection, opened again after a database restart.

        On PostgreSQL it is to the copy's database.
        """
        if self._connection is None:
            self._connection = (
                self.server.connect() if self.postgres is None else self.postgres.connect()
            )
        return self._connection

    def _close_connection(self) -> None:
        """Close the harness's connection before the database restarts."""
        if self._connection is not None:
            with contextlib.suppress(Exception):
                self._connection.close()
            self._connection = None

    def application_settings(self) -> dict[str, Any]:
        """Ask the side's settings which cache they use, and refuse the local-memory one.

        Returns:
            The cache backend, its location, ``CACHE_MIDDLEWARE_SECONDS``, and the
            isolation level a connection reports.

        Raises:
            WebRunError: If the settings fell back to Django's local-memory cache, or
                point at a memcached other than the harness's.
        """
        settings: dict[str, Any] = self.side.probe(['settings'], env=self.env)
        if LOCMEM_MARKER in str(settings['cache_backend']).lower():
            raise WebRunError(
                f'the application chose {settings["cache_backend"]}, the local-memory '
                f'fallback, rather than the harness memcached at {self.memcached.location}: '
                "is pymemcache installed in the side's environment, and memcached running?"
            )
        if settings['cache_location'] != self.memcached.location:
            raise WebRunError(
                f'the application caches at {settings["cache_location"]}, not at the harness '
                f'memcached {self.memcached.location}'
            )
        return settings

    def reset_search_tables(self) -> None:
        """Empty the search tables before a scenario.

        On MySQL the side's own reset option empties them; on PostgreSQL, where a run
        makes no step of the side's ``opus_import``, the harness does
        (`benchmarks.web_postgresql.PostgresWeb.reset_search_tables`).
        """
        if self.postgres is None:
            reset_search_tables(self.side, self.spelling, self.env, self.errors_log)
        else:
            self.postgres.reset_search_tables(self.connection)

    def stamp_schema_version(self) -> int | None:
        """Give the schema the version row this side checks for (`stamp_schema_version`).

        On PostgreSQL the copy's row is restamped the same way
        (`benchmarks.web_postgresql.PostgresWeb.restamp_version`); a copy without one is
        refused, since only the side's ``opus_import --write-schema-version`` writes one,
        and a run on PostgreSQL makes no step of the side's ``opus_import``.

        Returns:
            The side's version, or None for a side whose code has none.

        Raises:
            WebRunError: As `stamp_schema_version` raises, or on PostgreSQL when the copy
                has no version row or its state is not ``ready``.
        """
        if self.postgres is None:
            return stamp_schema_version(
                self.server, self.schema, self.side, self.spelling, self.env, self.errors_log
            )
        version = self.side.schema_version()
        if version is None:
            return None
        state = self.postgres.restamp_version(self.connection, version)
        if state is None:
            raise WebRunError(
                f'the copy {self.schema} has no schema_version row, and the side is schema '
                f'version {version}: copy an import whose --write-schema-version ran'
            )
        if state != SCHEMA_ROW_READY_STATE:
            raise WebRunError(
                f"the copy {self.schema}'s version row is {state!r}, not "
                f"{SCHEMA_ROW_READY_STATE!r}, and the side's application would answer every "
                'request 503'
            )
        return version

    def read_scope(self) -> None:
        """Read the served server's memory scope into `scope`, starting it if need be.

        Nothing is read for a server outside any scope (`scope_reader` None).
        """
        if self.scope_reader is None:
            return
        reading = self.scope_reader()
        if self.scope is None:
            self.scope = ScopePeak(reading)
        else:
            self.scope.add(reading)

    def restart_database(self, prefix: str) -> None:
        """Restart the database server cold before a scenario.

        On MySQL the restart alone is cold (``O_DIRECT``, no buffer pool dump). On
        PostgreSQL it is the server's cold restart, checked
        (`benchmarks.web_postgresql.PostgresWeb.cold_restart`). A restart makes a new
        memory scope, so the scope is read just after it, and just before it too once the
        run has restarted the server: the scope then holds the run's work alone, while
        before the run's first restart it holds whatever the server did before the run.

        Parameters:
            prefix: The scenario the restart comes before, ``web.<state>.<scenario>``.
        """
        self._close_connection()
        if self.scope is not None:
            self.read_scope()
        if self.postgres is None:
            self.server.restart()
        else:
            self.postgres.cold_restart(prefix)
        self.read_scope()

    def reset(self, state: str, *, prefix: str = '') -> float | None:
        """Bring the servers to a cold state before a scenario.

        Parameters:
            state: ``db-cold`` or ``app-cold``.
            prefix: The scenario the reset comes before, ``web.<state>.<scenario>``,
                which a PostgreSQL cold start is recorded under.

        Returns:
            The wall-clock of the side's ``warm_search``, which runs last when the state
            is one of `warm_states`; None when it does not run.

        Raises:
            WebRunError: If a worker has served a request once the servers are back up,
                which `require_cold` checks before the warm-up sends its own requests
                through them.
        """
        self.reset_search_tables()
        self.gunicorn.stop()
        if state == DB_COLD:
            self.restart_database(prefix)
        self.gunicorn.start()
        self.memcached.restart()
        self.require_cold()
        if state not in self.warm_states:
            return None
        return self.warm_search()

    def warm_search(self) -> float:
        """Run the side's ``opus_manage warm_search`` against the running server.

        Returns:
            Its wall-clock.

        Raises:
            WebRunError: If it exits non-zero, since the state would then not be the one
                the run sets out to measure.
        """
        started = time.perf_counter()
        finished = self.side.warm_search(self.env, f'{self.gunicorn.base_url}/')
        seconds = time.perf_counter() - started
        if finished.returncode != 0:
            raise WebRunError(
                f'warm_search exited {finished.returncode}:\n'
                f'{(finished.stdout + finished.stderr)[-4000:]}'
            )
        return seconds

    def require_cold(self) -> None:
        """Check that no worker has served a request since the application started.

        Raises:
            WebRunError: Naming what was served, if anything was.
        """
        served = self.gunicorn.served()
        if len(served) > 0:
            raise WebRunError(
                f'a cold scenario would start on workers that have served {served[:5]}'
            )

    def warm_up(self, issued: Sequence[tuple[Client, str]]) -> dict[str, int]:
        """Have every worker serve every request a scenario issued (`warm_every_worker`).

        Parameters:
            issued: Each request's client and URL, as the scenario issued them.

        Returns:
            The rounds it took and the requests it issued.
        """
        return warm_every_worker(
            issued,
            workers=self.gunicorn.worker_pids(),
            concurrency=self.gunicorn.workers * self.gunicorn.threads,
            served_by=self.gunicorn.served_by,
            issue=issue_concurrently,
        )

    def _scenario_start(self) -> tuple[dict[str, int], dict[str, str]]:
        """Snapshot the counters and empty the statement statistics before a scenario.

        On PostgreSQL there are neither MySQL's counters nor its statement statistics
        (`benchmarks.web_postgresql.NOT_APPLICABLE`).

        Returns:
            The server's counters, empty on PostgreSQL, and memcached's statistics.
        """
        if self.postgres is not None:
            return {}, self.memcached.stats()
        query(self.connection, 'TRUNCATE performance_schema.events_statements_summary_by_digest')
        return global_status(self.connection), self.memcached.stats()

    def _scenario_end(
        self, prefix: str, run: dict[str, Any], before: tuple[dict[str, int], dict[str, str]]
    ) -> int:
        """Record what the server, memcached and workers did during a scenario.

        Parameters:
            prefix: The scenario's metric prefix, ``web.<state>.<scenario>``.
            run: The run to record into.
            before: What `_scenario_start` returned.

        Returns:
            The memcached evictions during the scenario, which `require_clean_scenario`
            checks rather than the run recording them.
        """
        metrics = run['metrics']
        if self.postgres is None:
            self._record_mysql_statements(prefix, run, before[0])
        metrics[f'{prefix}.table_count'] = base_table_count(self.connection, self.schema)
        stats = self.memcached.stats()
        self._cache_gets += int(stats['cmd_get']) - int(before[1]['cmd_get'])
        metrics[f'{prefix}.worker_peak_rss_kb'] = max(
            (read_kb(Path(f'/proc/{pid}/status'), 'VmHWM') for pid in self.gunicorn.worker_pids()),
            default=0,
        )
        return int(stats['evictions']) - int(before[1]['evictions'])

    def _record_mysql_statements(
        self, prefix: str, run: dict[str, Any], before: Mapping[str, int]
    ) -> None:
        """Record what the MySQL server's counters and statement statistics say of a scenario.

        Parameters:
            prefix: The scenario's metric prefix, ``web.<state>.<scenario>``.
            run: The run to record into: each of `SCENARIO_COUNTERS`' movement, the
                statements executed against the schema, and the `TOP_DIGESTS` statement
                shapes with the most total latency.
            before: The counters `_scenario_start` read.
        """
        metrics = run['metrics']
        after = global_status(self.connection)
        for name, delta in counter_deltas(before, after, SCENARIO_COUNTERS).items():
            metrics[f'{prefix}.server.{name}'] = delta
        statements = query(
            self.connection,
            'SELECT COALESCE(SUM(COUNT_STAR), 0) FROM '
            'performance_schema.events_statements_summary_by_digest WHERE SCHEMA_NAME = %s',
            [self.schema],
        )
        metrics[f'{prefix}.statements'] = int(statements[0][0])
        digests = query(
            self.connection,
            'SELECT DIGEST_TEXT, COUNT_STAR, SUM_TIMER_WAIT, QUANTILE_95, '
            'SUM_SORT_MERGE_PASSES, SUM_CREATED_TMP_DISK_TABLES FROM '
            'performance_schema.events_statements_summary_by_digest WHERE SCHEMA_NAME = %s '
            f'ORDER BY SUM_TIMER_WAIT DESC LIMIT {TOP_DIGESTS}',  # nosec B608 - a constant
            [self.schema],
        )
        run['details'].setdefault('top_statements', {})[prefix] = [
            {
                'digest_text': text,
                'count': int(count),
                'total_s': int(total) / 1e12,
                'p95_s': int(quantile) / 1e12,
                'sort_merge_passes': int(merges),
                'tmp_disk_tables': int(disk),
            }
            for text, count, total, quantile, merges, disk in digests
        ]

    def run_scenario(
        self, state: str, scenario: Scenario, run: dict[str, Any], client: Client
    ) -> list[tuple[Client, str]]:
        """Issue one sequential scenario once and record it under a state.

        Parameters:
            state: The state it is recorded as.
            scenario: The scenario.
            run: The run to record into.
            client: The scenario's client: a new one after a reset, the same one again
                for the warm repetition, as a browser keeps its session.

        Returns:
            Each request's client and URL as issued, untimed ones included.

        Raises:
            WebRunError: If a request failed or memcached evicted anything
                (`require_clean_scenario`).
        """
        prefix = f'web.{state}.{scenario.name}'
        before = self._scenario_start()
        timings = run_sequence(client, scenario)
        evictions = self._scenario_end(prefix, run, before)
        require_clean_scenario(prefix, [timing for timing in timings if timing.failed], evictions)
        timed = [
            timing
            for timing, request in zip(timings, scenario.requests, strict=True)
            if request.timed
        ]
        metrics = run['metrics']
        metrics[f'{prefix}.wall_s'] = (timed[-1].started + timed[-1].latency_s) - timed[0].started
        for timing in timed:
            metrics[f'{prefix}.{timing.name}.latency_s'] = timing.latency_s
        return [(client, timing.url) for timing in timings]

    def run_concurrency_half(
        self,
        state: str,
        concurrency: Concurrency,
        half: str,
        run: dict[str, Any],
        clients: list[Client],
    ) -> list[tuple[Client, str]]:
        """Run one half of the concurrency scenario once under a state.

        Parameters:
            state: The state it is recorded as.
            concurrency: The scenario.
            half: ``distinct`` (a new search for each user) or ``shared`` (one new search
                that every user asks for).
            run: The run to record into.
            clients: The half's users' clients, kept across the warm repetition.

        Returns:
            Every request's client and URL as issued.

        Raises:
            WebRunError: If a request failed or memcached evicted anything
                (`require_clean_scenario`).
        """
        if half == 'distinct':
            searches = [concurrency.distinct.format(i=i) for i in range(concurrency.users)]
        else:
            searches = [concurrency.shared] * concurrency.users
        prefix = f'web.{state}.concurrency.{half}'
        before = self._scenario_start()
        outcome = run_concurrency_half(clients, searches, concurrency.fanout)
        evictions = self._scenario_end(prefix, run, before)
        require_clean_scenario(prefix, outcome.failed, evictions)
        run['samples'][f'{prefix}.latency_s'] = outcome.latencies
        run['metrics'][f'{prefix}.p95_s'] = p95(outcome.latencies)
        run['metrics'][f'{prefix}.throughput_per_s'] = outcome.throughput_per_s
        return list(outcome.issued)

    def one_run(self) -> dict[str, Any]:
        """Make one run: a pass for each of `cold_states`, the db-cold pass first.

        A run whose server is in a memory scope (`scope_reader`) records in its details,
        as ``memory_scope``, the scope's limit and the largest ``memory.peak`` the run's
        own work reached (`restart_database`): read just after each database restart,
        just before every restart but the run's first, and when the run ends. A run that
        never restarts the server also reads it when it starts, so its peak is the
        scope's since the server started; ``memory_scope`` then says so, with ``since``
        ``server_start`` rather than ``first_restart``. A run on PostgreSQL records each db-cold reset's cold start under
        the scenario it came before, as ``cold_start``.

        Returns:
            The result run.

        Raises:
            WebRunError: If a scenario's request failed or memcached evicted anything
                during it, or if memcached answered no lookup in any scenario of the run.
        """
        run = new_run('web')
        self._cache_gets = 0
        self.scope = None
        restarts = DB_COLD in self.cold_states
        if not restarts:
            self.read_scope()
        base_url = self.gunicorn.base_url
        concurrency = self.config.concurrency
        warmups = run['details'].setdefault('warmup', {})
        warm_searches = run['details'].setdefault('warm_search_s', {})
        if self.promotion_source is not None:
            time_promotion(self, run)
        for state in self.cold_states:
            for scenario in self.config.scenarios:
                prefix = f'web.{state}.{scenario.name}'
                warmed = self.reset(state, prefix=prefix)
                if warmed is not None:
                    warm_searches[prefix] = warmed
                # One cookie jar per scenario, emptied only by the reset.
                client = Client(base_url)
                issued = self.run_scenario(state, scenario, run, client)
                if state == APP_COLD:
                    warmups[f'web.warm.{scenario.name}'] = self.warm_up(issued)
                    self.run_scenario('warm', scenario, run, client)
            if concurrency is None:
                continue
            # Each half starts cold, so neither is measured on what the other loaded.
            for half in ('distinct', 'shared'):
                prefix = f'web.{state}.concurrency.{half}'
                warmed = self.reset(state, prefix=prefix)
                if warmed is not None:
                    warm_searches[prefix] = warmed
                clients = [Client(base_url) for _ in range(concurrency.users)]
                issued = self.run_concurrency_half(state, concurrency, half, run, clients)
                if state == APP_COLD:
                    warmups[f'web.warm.concurrency.{half}'] = self.warm_up(issued)
                    self.run_concurrency_half('warm', concurrency, half, run, clients)
        if self._cache_gets == 0:
            raise WebRunError(
                'memcached answered no lookup in any scenario of the run: the application '
                'is not using the harness memcached'
            )
        self.read_scope()
        if self.scope is not None:
            run['details']['memory_scope'] = {
                **self.scope.record(),
                'since': 'first_restart' if restarts else 'server_start',
            }
        if self.postgres is not None:
            run['details']['cold_start'] = self.postgres.take_cold_starts()
        return run


def _parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    """Read the command line.

    Parameters:
        argv: The arguments, or None for the command line's.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(
        prog='python -m benchmarks.bench_web',
        description='Time the web scenarios of one side against a gunicorn the harness starts.',
    )
    parser.add_argument('--scale', choices=SCALES, required=True)
    parser.add_argument('--side', choices=SIDES, required=True)
    parser.add_argument('--pr', required=True)
    parser.add_argument('--session', required=True)
    parser.add_argument('--date', default=None)
    parser.add_argument('--python', type=Path, required=True)
    parser.add_argument('--repo-root', type=Path, required=True)
    parser.add_argument('--runs', type=int, default=None, help="default: web.toml's for the scale")
    parser.add_argument('--schema', default=None, help="serve this schema instead of the import's")
    parser.add_argument(
        '--warm',
        action='append',
        choices=COLD_STATES,
        default=[],
        help="end this cold state's reset with the side's warm_search, as after a deploy, "
        "beside the states web.toml's [warm] names; repeatable",
    )
    parser.add_argument(
        '--promotion-carts',
        type=int,
        default=None,
        metavar='N',
        help="time each run's promotion window, from the application's stop to its start: "
        "the side's carry-over of N planted cart rows into the served schema, and the "
        'cache restart',
    )
    parser.add_argument(
        '--threads',
        type=int,
        default=None,
        metavar='N',
        help="threads per gunicorn worker in place of web.toml's, which server_model "
        'records; for a thread sweep',
    )
    parser.add_argument(
        '--users',
        type=int,
        default=None,
        metavar='N',
        help="the concurrency scenario's simulated users in place of web.toml's",
    )
    parser.add_argument(
        '--concurrency-only',
        action='store_true',
        help='run the concurrency scenario alone, without the sequential scenarios',
    )
    parser.add_argument(
        '--app-cold-only',
        action='store_true',
        help='make each run the app-cold pass alone, with its warm repetitions, against a '
        'MySQL server already running, which the command never starts, restarts or stops, '
        'so another process can use it meanwhile',
    )
    parser.add_argument(
        '--brand',
        choices=BRANDS,
        default=BRANDS[0],
        help='the database the application runs on: the MySQL schema, or its copy on the '
        "harness's PostgreSQL server in the application layout; names the result file",
    )
    parser.add_argument(
        '--database',
        default=None,
        help=f'PostgreSQL: the database holding the copy (default {DEFAULT_DATABASE})',
    )
    parser.add_argument(
        '--copy',
        type=Path,
        default=None,
        metavar='DIR',
        help="PostgreSQL: the copy's dump directory, holding a clean verification of the "
        'database by python -m benchmarks.brand_copy verify',
    )
    parser.add_argument(
        '--memory-scope',
        action='store_true',
        help='MySQL: serve from a server held to the memory budget in its scope, as '
        "PostgreSQL's always is, with the PostgreSQL server stopped, and record the "
        "scope's peak; the form of a MySQL run compared with PostgreSQL",
    )
    parser.add_argument(
        '--server-file',
        type=Path,
        default=SERVER_TOML,
        help='a file in the form of server.toml to read the PostgreSQL server a '
        'PostgreSQL run serves from, in place of scenarios/server.toml',
    )
    args = parser.parse_args(argv)
    args.server_file = args.server_file.expanduser()
    return args


def postgres_web(args: argparse.Namespace, schema: str) -> PostgresWeb:
    """Describe the PostgreSQL server and copy a PostgreSQL run serves.

    Parameters:
        args: The command line, whose ``--server-file`` names the server, whose
            ``--database`` the copy's database, and whose ``--copy`` the dump directory
            holding the copy's verification.
        schema: The copy's schema.

    Returns:
        The server and copy; nothing is connected.

    Raises:
        ServerError: If the server file cannot be read or used, the dump directory holds
            no clean verification of the database
            (`benchmarks.brand_copy.read_verified_copy`) or one of another schema, or the
            schema's saved name would be cut short.
    """
    database = DEFAULT_DATABASE if args.database is None else args.database
    try:
        config = load_postgres_config(path=args.server_file)
    except OSError as err:
        raise ServerError(f'cannot read the server file {args.server_file}: {err}') from err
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


def main(argv: Sequence[str] | None = None) -> None:
    """Make the web runs the command line asks for and record them.

    Parameters:
        argv: The arguments, or None for the command line's.
    """
    args = _parse_arguments(argv)
    refusals = brand_refusals(args)
    if len(refusals) > 0:
        sys.exit('\n'.join(refusals))
    require_no_pythonpath()
    server_config, memcached_binary = load_server_config()
    reexec_with_socket(
        server_config, 'benchmarks.bench_web', sys.argv[1:] if argv is None else argv
    )
    try:
        config = with_overrides(
            load_web_config(scale=args.scale),
            threads=args.threads,
            users=args.users,
            concurrency_only=args.concurrency_only,
        )
    except ScenarioError as e:
        sys.exit(str(e))
    server = MysqlServer(server_config, memory_scope=args.memory_scope)
    memcached = MemcachedServer(
        memcached_binary, config.server.memcached_port, config.server.memcached_mb
    )
    side = measured_side(args.python, args.repo_root)
    spelling = Spelling.from_help(side.import_help())
    label = make_label(
        pr=args.pr,
        side=args.side,
        scale=args.scale,
        session=args.session,
        date=args.date,
        brand=args.brand,
    )
    schema, holdings = side_schema(label, args.schema)
    warm_states = config.warm | frozenset(args.warm)
    steps = deploy_steps(
        warm_states,
        args.promotion_carts,
        has_warm_search=len(warm_states) > 0 and side.has_warm_search(),
        spelling=spelling,
    )
    postgres: PostgresWeb | None = None
    scope_reader: Callable[[], ScopeMemory] | None = (
        server.held_to_budget if args.memory_scope else None
    )
    if args.brand == web_postgresql.BRAND:
        try:
            postgres = postgres_web(args, schema)
        except ServerError as e:
            sys.exit(str(e))
        scope_reader = postgres.memory_scope
    bench = WebBench(
        server=server,
        memcached=memcached,
        side=side,
        spelling=spelling,
        label=label,
        config=config,
        schema=schema,
        holdings=holdings,
        warm_states=steps.warm_states,
        cold_states=cold_states(app_cold_only=args.app_cold_only),
        postgres=postgres,
        scope_reader=scope_reader,
    )
    count = config.runs[args.scale] if args.runs is None else args.runs
    try:
        held = hold_served_server(server, postgres, app_cold_only=args.app_cold_only)
    except ServerError as e:
        sys.exit(str(e))
    with held:
        bench.write_configuration()
        if postgres is not None:
            try:
                postgres.require_served(
                    lambda: side.probe(['database'], env=bench.env), bench.connection
                )
            except ServerError as e:
                sys.exit(str(e))
        try:
            environment: dict[str, Any] = {
                **host_environment(),
                **side.environment(),
                **served_server_facts(bench, server),
                'skipped_steps': [*spelling.skipped_steps, *steps.skipped],
                **steps.environment(),
                'web_scenario_hash': scenario_hash([config.path]),
                'server_model': bench.gunicorn.server_model,
                'concurrency_users': None
                if config.concurrency is None
                else config.concurrency.users,
                'concurrency_only': args.concurrency_only,
                'cold_states': list(bench.cold_states),
                'app_loading': 'eager',
                'cache_owned': True,
            }
            require_connection_room(bench)
        except ServerError as e:
            sys.exit(str(e))
        if postgres is None:
            make_runs(bench, environment, steps, count)
        else:
            make_runs_on_copy(bench, environment, steps, count)


if __name__ == '__main__':
    main()
