"""How a session sends each unit, times it, records it and recovers from its failures."""

import contextlib
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from benchmarks.bench_server import GIB
from benchmarks.brand_probe import (
    ColumnClass,
    ProbeBlock,
    Session,
    SessionPlan,
    Variant,
    checksum_rows,
)
from benchmarks.brand_probe._session import (
    BASELINE,
    COLD,
    RUN_KIND,
    WARM,
    ProbeError,
    block_seconds,
    kept_rows_name,
    session_metrics,
    statement_counts,
)
from benchmarks.memory_scope import ScopeMemory
from tests.benchmarks.conftest import BLOCK, BLOCKS, probe_script

#: The cgroup the fake server's scope is.
SCOPE_CGROUP = '/user.slice/app.slice/opus-bench-postgresql.scope'


class FakeError(Exception):
    """A statement failed."""


class FakeTimeoutError(FakeError):
    """A statement ran past its limit."""


@dataclass
class FakeServer:
    """A server that logs what it is sent and answers from a table of rows.

    Attributes:
        rows: The rows returned for a statement containing each key.
        failing: Statements containing any of these raise, with the exception given.
        sent: Every statement sent, in order, per connection.
        other_running: Whether the other brand's server runs.
        running: Whether this one answers.
        cold_starts: How many cold starts were made.
        cached_after_start: What each cold start reports as still cached.
        scratch: Whether a scratch schema exists before the session: None for none,
            ``marked`` for one the probe made, ``unmarked`` for one it did not.
        parameters: The parameters of every counting query.
        peaks: The scope's ``memory.peak`` at each reading, the last repeated.
        scope_checks: How many times the scope was read.
    """

    rows: dict[str, list[tuple[Any, ...]]] = field(default_factory=dict)
    failing: dict[str, FakeError] = field(default_factory=dict)
    breaking: set[str] = field(default_factory=set)
    leaving_open: set[str] = field(default_factory=set)
    sent: list[list[str]] = field(default_factory=list)
    other: bool = False
    running: bool = True
    cold_starts: int = 0
    cached_after_start: int = 0
    scratch: str | None = None
    parameters: list[tuple[str, ...]] = field(default_factory=list)
    peaks: list[int] = field(default_factory=lambda: [GIB // 2])
    scope_checks: int = 0


class FakeCursor:
    """A cursor of a `FakeServer` connection."""

    def __init__(self, connection: 'FakeConnection') -> None:
        """Start a cursor logging into its connection's log."""
        self.connection = connection
        self.server = connection.server
        self.log = connection.log
        self.description: list[tuple[str, int]] | None = None
        self.rowcount = -1
        self._rows: list[tuple[Any, ...]] = []

    def execute(self, text: str, parameters: tuple[str, ...] | None = None) -> None:
        """Log a statement, then raise or answer as the server's tables say.

        ``BEGIN`` opens a transaction and ``COMMIT`` or ``ROLLBACK`` ends it; a statement
        among `FakeServer.breaking` breaks the connection, and one among
        `FakeServer.leaving_open` opens a transaction. A count from
        ``information_schema`` answers from `FakeServer.scratch`.
        """
        if self.connection.broken:
            raise FakeError('the connection is broken')
        self.log.append(text)
        if parameters is not None:
            self.server.parameters.append(parameters)
            found = self.server.scratch is not None
            if 'information_schema.tables' in text:
                found = self.server.scratch == 'marked'
            self._rows = [(int(found),)]
            return
        if text in self.server.breaking:
            self.connection.broken = True
            raise FakeError('server closed the connection unexpectedly')
        for fragment, error in self.server.failing.items():
            if fragment in text:
                raise error
        if text == 'BEGIN' or text in self.server.leaving_open:
            self.connection.in_transaction = True
        elif text in {'COMMIT', 'ROLLBACK'}:
            self.connection.in_transaction = False
        self._rows = []
        self.description = None
        self.rowcount = 0
        if text.startswith('INSERT'):
            self.rowcount = 3
        elif text.startswith('SELECT'):
            self._rows = next(
                (rows for key, rows in self.server.rows.items() if key in text), [(1,), (2,)]
            )
            self.description = [('id', 3)]
            self.rowcount = len(self._rows)

    def fetchall(self) -> list[tuple[Any, ...]]:
        """Return the last statement's rows."""
        return list(self._rows)

    def close(self) -> None:
        """Close nothing."""


class FakeConnection:
    """A connection of a `FakeServer`."""

    def __init__(self, server: FakeServer) -> None:
        """Open a connection whose statements are logged together."""
        self.server = server
        self.log: list[str] = []
        self.broken = False
        self.in_transaction = False
        server.sent.append(self.log)

    def cursor(self) -> FakeCursor:
        """Return a cursor."""
        return FakeCursor(self)

    def close(self) -> None:
        """Close nothing."""


@dataclass
class FakeTarget:
    """A PostgreSQL target on a `FakeServer`."""

    server: FakeServer
    brand: str = 'postgresql'
    errors: tuple[type[BaseException], ...] = (FakeError,)
    COLD_FIGURE = 'cached_pages_after_eviction'

    def connect(self) -> FakeConnection:
        """Open a connection."""
        return FakeConnection(self.server)

    def memory_scope(self) -> ScopeMemory:
        """Read the scope, its peak the next of the server's."""
        peaks = self.server.peaks
        peak = peaks[min(self.server.scope_checks, len(peaks) - 1)]
        self.server.scope_checks += 1
        return ScopeMemory(SCOPE_CGROUP, memory_max=GIB, swap_max=0, current=0, peak=peak)

    def error_class(self, error: BaseException) -> str:
        """Name a failure's class."""
        return type(error).__name__

    def is_running(self) -> bool:
        """Return whether the server answers."""
        return self.server.running

    def other_running(self) -> bool:
        """Return whether the other brand's server runs."""
        return self.server.other

    def cold_start(self) -> dict[str, Any]:
        """Count a cold start."""
        self.server.cold_starts += 1
        return {self.COLD_FIGURE: self.server.cached_after_start}

    def column_classes(self, description: Any) -> list[ColumnClass]:
        """Every column is canonicalized by its values."""
        return [ColumnClass.VALUE for _ in description]

    def failure(self, error: BaseException) -> str:
        """Name a failure."""
        return 'timeout' if isinstance(error, FakeTimeoutError) else 'error'

    def broken(self, connection: FakeConnection) -> bool:
        """Say whether a failure broke the connection."""
        return connection.broken

    def transaction_open(self, connection: FakeConnection) -> bool | None:
        """Say whether the connection has a transaction open."""
        return connection.in_transaction

    def explain(self, cursor: FakeCursor, text: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Plan a statement."""
        cursor.execute(f'EXPLAIN {text}')
        return {'shape': 'scan'}, {'plan': text}


VARIANT = Variant('random_page_cost_1_1', 'postgresql', {'random_page_cost': '1.1'}, (WARM,))


def _plan(
    tmp_path: Path,
    passes: tuple[str, ...] = (WARM,),
    variants: tuple[Variant, ...] = (VARIANT,),
    *,
    beside_other_server: bool = False,
    blocks: tuple[ProbeBlock, ...] = (BLOCK,),
    connection_samples: int = 0,
) -> SessionPlan:
    """Return a plan over the test block alone, timed twice per warm pass.

    No connection cost is measured unless asked, so the connections a test counts are
    the passes' and the plans'.
    """
    return SessionPlan(
        blocks=blocks,
        passes=passes,
        repetitions=2,
        variants=variants,
        scratch_dir=tmp_path / 'scratch',
        beside_other_server=beside_other_server,
        connection_samples=connection_samples,
        connection_block=BLOCK.tag,
    )


def _warm_log(server: FakeServer) -> list[str]:
    """Return what the warm pass's kept connection was sent: the second connection."""
    return server.sent[1]


@pytest.fixture
def server() -> FakeServer:
    """Return a server answering every statement."""
    return FakeServer()


def _session(server: FakeServer, plan: SessionPlan) -> Session:
    """Return a PostgreSQL session on the fake server."""
    return Session(FakeTarget(server), probe_script('postgresql'), plan)  # type: ignore[arg-type]


def _units(run: dict[str, Any], variant: str = BASELINE) -> list[dict[str, Any]]:
    """Return the first timed execution's unit records of the warm pass."""
    executions = run['details']['passes'][WARM][variant]['blocks'][BLOCK.tag]['executions']
    return list(executions[0]['units'])


def test_a_warm_pass_times_each_block_as_often_as_planned(
    server: FakeServer, tmp_path: Path
) -> None:
    """Warm-ups are not recorded; the timed executions are."""
    run = _session(server, _plan(tmp_path)).run()
    blocks = run['details']['passes'][WARM][BASELINE]['blocks']
    assert len(blocks[BLOCK.tag]['executions']) == 2


def test_a_warm_pass_keeps_one_connection_for_every_block(
    server: FakeServer, tmp_path: Path
) -> None:
    """Create and drop of the scratch schema, one connection for the pass, one for plans."""
    run = _session(server, _plan(tmp_path, variants=(), blocks=tuple(BLOCKS))).run()
    assert len(server.sent) == 1 + 1 + 1 + 1
    assert run['details']['warm_connection'] == 'kept'
    assert run['details']['passes'][WARM][BASELINE]['connections'] == {
        'opened': 1,
        'reconnected': [],
        'transactions_rolled_back': [],
    }


def test_the_kept_connection_is_set_up_once(server: FakeServer, tmp_path: Path) -> None:
    """The set-up runs when the connection opens, not before each block."""
    _session(server, _plan(tmp_path, variants=(), blocks=tuple(BLOCKS))).run()
    setup = probe_script('postgresql').setup({})
    assert _warm_log(server)[: len(setup)] == list(setup)
    assert _warm_log(server).count(setup[0]) == 1


def test_each_execution_on_a_kept_connection_is_cleaned_up(
    server: FakeServer, tmp_path: Path
) -> None:
    """After each warm-up and timed execution: the limit lifted, the scratch table dropped."""
    _session(server, _plan(tmp_path, variants=())).run()
    clean_up = list(probe_script('postgresql').clean_up(BLOCK))
    log = _warm_log(server)
    found = [i for i in range(len(log)) if log[i : i + len(clean_up)] == clean_up]
    assert clean_up[0] == 'RESET statement_timeout'
    assert any(text.startswith('DROP TABLE IF EXISTS') for text in clean_up)
    assert len(found) == 1 + 2


def test_a_transaction_left_open_is_rolled_back_and_recorded(
    server: FakeServer, tmp_path: Path
) -> None:
    """Nothing reaches the next block, and the pass says what was found."""
    server.leaving_open.add('SELECT "t"."id" FROM "t"')
    run = _session(server, _plan(tmp_path, variants=())).run()
    connections = run['details']['passes'][WARM][BASELINE]['connections']
    assert connections['transactions_rolled_back'] == [BLOCK.tag] * 3
    assert _warm_log(server)[-len(probe_script('postgresql').clean_up(BLOCK)) - 1] == 'ROLLBACK'


def test_no_rollback_is_sent_where_the_connection_says_none_is_open(
    server: FakeServer, tmp_path: Path
) -> None:
    """A rollback with nothing open would only write a warning to the server's log."""
    _session(server, _plan(tmp_path, variants=())).run()
    clean_up = list(probe_script('postgresql').clean_up(BLOCK))
    log = _warm_log(server)
    found = [i for i in range(len(log)) if log[i : i + len(clean_up)] == clean_up]
    assert len(found) == 3
    assert all(log[i - 1] != 'ROLLBACK' for i in found)


def test_a_broken_connection_is_replaced_and_recorded(server: FakeServer, tmp_path: Path) -> None:
    """The unit is marked, a new connection set up the same way, and the pass goes on."""
    server.breaking.add('SELECT "t"."id" FROM "t"')
    run = _session(server, _plan(tmp_path)).run()
    units = _units(run)
    assert (units[-1]['outcome'], units[-1]['connection_lost']) == ('error', True)
    connections = run['details']['passes'][WARM][BASELINE]['connections']
    assert connections['opened'] == 1 + 3
    assert [entry['key'] for entry in connections['reconnected']] == ['search.x/count#6'] * 3
    variant_logs = [log for log in server.sent if "SET random_page_cost TO '1.1'" in log]
    assert len(variant_logs) == 1 + 3 + 1


def test_a_cold_execution_has_a_connection_of_its_own(server: FakeServer, tmp_path: Path) -> None:
    """The restart forces a new connection; nothing is cleaned up after it."""
    run = _session(server, _plan(tmp_path, passes=(COLD,), variants=(), blocks=tuple(BLOCKS))).run()
    assert len(server.sent) == 1 + len(BLOCKS) + 1 + 1
    assert run['details']['passes'][COLD][BASELINE]['connections']['opened'] == len(BLOCKS)
    clean_up = list(probe_script('postgresql').clean_up(BLOCK))
    log = server.sent[1]
    assert not any(log[i : i + len(clean_up)] == clean_up for i in range(len(log)))


def test_the_scratch_schema_is_created_first_and_dropped_last(
    server: FakeServer, tmp_path: Path
) -> None:
    """The builds' schema, marked as the probe's, does not outlive the session."""
    _session(server, _plan(tmp_path)).run()
    assert (server.sent[0], server.sent[-1]) == (
        [
            'SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name = %s',
            'CREATE SCHEMA "bench_probe_scratch"',
            'CREATE TABLE "bench_probe_scratch"."brand_probe_scratch_mark" (id INTEGER)',
        ],
        ['DROP SCHEMA IF EXISTS "bench_probe_scratch" CASCADE'],
    )


def test_the_scratch_schema_is_looked_up_by_name(server: FakeServer, tmp_path: Path) -> None:
    """The name is passed as a parameter, not written into the statement."""
    _session(server, _plan(tmp_path)).run()
    assert server.parameters == [('bench_probe_scratch',)]


def test_a_scratch_schema_the_probe_did_not_make_is_refused_and_kept(
    server: FakeServer, tmp_path: Path
) -> None:
    """A schema of the name without the mark is someone else's: nothing is run or dropped."""
    server.scratch = 'unmarked'
    with pytest.raises(ProbeError, match='exists and is not one the probe made'):
        _session(server, _plan(tmp_path)).run()
    assert not any('DROP SCHEMA' in text for log in server.sent for text in log)


def test_a_scratch_schema_a_session_left_behind_is_made_again(
    server: FakeServer, tmp_path: Path
) -> None:
    """One carrying the mark is dropped before it is made, so no build finds old tables."""
    server.scratch = 'marked'
    _session(server, _plan(tmp_path)).run()
    assert server.sent[0][2:4] == [
        'DROP SCHEMA IF EXISTS "bench_probe_scratch" CASCADE',
        'CREATE SCHEMA "bench_probe_scratch"',
    ]


def test_a_scratch_schema_half_made_is_dropped(server: FakeServer, tmp_path: Path) -> None:
    """A schema whose mark could not be made would be refused next time, so it is dropped."""
    server.failing['brand_probe_scratch_mark" (id'] = FakeError('disk full')
    with pytest.raises(ProbeError, match='disk full'):
        _session(server, _plan(tmp_path)).run()
    assert server.sent[-1] == ['DROP SCHEMA IF EXISTS "bench_probe_scratch" CASCADE']


def test_a_scratch_schema_that_could_not_be_made_is_never_dropped(
    server: FakeServer, tmp_path: Path
) -> None:
    """A creation that failed may have met another's schema of that name, so it is left."""
    server.failing['CREATE SCHEMA "bench_probe_scratch"'] = FakeError('already exists')
    with pytest.raises(ProbeError, match='already exists'):
        _session(server, _plan(tmp_path)).run()
    assert not any(
        statement.startswith('DROP') for connection in server.sent for statement in connection
    )


def test_every_unit_is_recorded_in_block_order(server: FakeServer, tmp_path: Path) -> None:
    """Reads, the locking read, the build and its SELECT, then the limited read."""
    run = _session(server, _plan(tmp_path)).run()
    assert [(u['key'], u['part'], u['outcome']) for u in _units(run)] == [
        ('search.x/count#1', 'statement', 'ok'),
        ('search.x/count#2', 'statement', 'ok'),
        ('search.x/count#3', 'build', 'ok'),
        ('search.x/count#3', 'select', 'ok'),
        ('search.x/count#6', 'statement', 'ok'),
    ]


def test_a_build_records_the_rows_it_inserted(server: FakeServer, tmp_path: Path) -> None:
    """The insert's row count is compared between the brands."""
    run = _session(server, _plan(tmp_path)).run()
    assert _units(run)[2]['inserted'] == 3


def test_a_read_records_its_rows_and_checksums(server: FakeServer, tmp_path: Path) -> None:
    """A fetch is summarized by its count and two checksums."""
    run = _session(server, _plan(tmp_path)).run()
    assert sorted(_units(run)[0]) == [
        'execute_s',
        'fetch_s',
        'key',
        'multiset',
        'ordered',
        'outcome',
        'part',
        'rows',
        'seconds',
    ]
    expected, _ = checksum_rows([(1,), (2,)], [ColumnClass.VALUE])
    first = _units(run)[0]
    assert (first['rows'], first['ordered'], first['multiset']) == (
        2,
        expected.ordered,
        expected.multiset,
    )


def test_a_read_s_time_is_its_execution_and_its_fetch(server: FakeServer, tmp_path: Path) -> None:
    """The two are recorded apart, and the time compared is their sum."""
    record = _units(_session(server, _plan(tmp_path)).run())[0]
    assert record['seconds'] == pytest.approx(record['execute_s'] + record['fetch_s'])


def test_a_failure_records_its_error_class(server: FakeServer, tmp_path: Path) -> None:
    """The comparison names what each server did with a statement it leaves out."""
    server.failing['INSERT INTO'] = FakeError('duplicate key')
    record = _units(_session(server, _plan(tmp_path, variants=())).run())[2]
    assert record['error_class'] == 'FakeError'


def test_a_variant_is_set_up_on_its_connections(server: FakeServer, tmp_path: Path) -> None:
    """The variant's warm pass runs on a connection that sets it, and so do its plans."""
    _session(server, _plan(tmp_path)).run()
    assert sum("SET random_page_cost TO '1.1'" in log for log in server.sent) == 1 + 1


def test_a_cold_pass_restarts_before_each_block_and_runs_it_once(
    server: FakeServer, tmp_path: Path
) -> None:
    """The variant is not timed in the cold pass."""
    run = _session(server, _plan(tmp_path, passes=(COLD,))).run()
    block = run['details']['passes'][COLD][BASELINE]['blocks'][BLOCK.tag]
    assert (server.cold_starts, len(block['executions']), block['cold_start']) == (
        1,
        1,
        {'cached_pages_after_eviction': 0},
    )


@pytest.mark.parametrize(('cached', 'cold'), [(256, True), (257, False)], ids=['at', 'above'])
def test_a_start_that_was_not_cold_stops_the_session(
    server: FakeServer, tmp_path: Path, cached: int, cold: bool
) -> None:
    """The figure's value and the limit are named; a value at the limit passes."""
    server.cached_after_start = cached
    plan = dataclasses.replace(_plan(tmp_path, passes=(COLD,)), cold_start_limit=256)
    checking = (
        contextlib.nullcontext()
        if cold
        else pytest.raises(
            ProbeError, match='was not cold: cached_pages_after_eviction is 257, above the limit'
        )
    )
    with checking:
        _session(server, plan).run()


def test_the_session_records_the_scope_it_ran_in(server: FakeServer, tmp_path: Path) -> None:
    """The limit read from the running scope, and the cold-start limit checked."""
    plan = dataclasses.replace(_plan(tmp_path), cold_start_limit=256)
    details = _session(server, plan).run()['details']
    assert (details['memory_scope'], details['cold_start_limit']) == (
        {'cgroup': SCOPE_CGROUP, 'memory_max_bytes': GIB, 'swap_max_bytes': 0},
        {'figure': 'cached_pages_after_eviction', 'limit': 256},
    )


def test_a_cold_pass_records_the_largest_peak_of_its_scopes(
    server: FakeServer, tmp_path: Path
) -> None:
    """A restart begins a new scope, so each is read before it ends and the largest kept."""
    server.peaks = [1, 1, 9, 3, 2]
    run = _session(server, _plan(tmp_path, passes=(COLD,))).run()
    assert run['details']['passes'][COLD][BASELINE]['memory_scope'] == {
        'memory_max_bytes': GIB,
        'peak_bytes': 9,
    }


def test_a_timeout_is_recorded_as_a_timeout_and_the_limit_lifted(
    server: FakeServer, tmp_path: Path
) -> None:
    """The connection is left as a successful statement would leave it."""
    server.failing['SELECT "t"."id" FROM "t"'] = FakeTimeoutError('canceling statement')
    run = _session(server, _plan(tmp_path, variants=())).run()
    record = _units(run)[-1]
    assert (record['outcome'], record['error']) == ('timeout', 'canceling statement')
    log = _warm_log(server)
    failed = log.index('SELECT "t"."id" FROM "t"')
    assert log[failed + 1] == 'RESET statement_timeout'
    assert 'connection_lost' not in record


def test_a_failed_build_is_rolled_back_and_its_table_dropped(
    server: FakeServer, tmp_path: Path
) -> None:
    """An error is recorded as an error, and the session goes on."""
    server.failing['INSERT INTO'] = FakeError('duplicate key')
    run = _session(server, _plan(tmp_path, variants=())).run()
    record = _units(run)[2]
    assert record['outcome'] == 'error'
    log = _warm_log(server)
    failed = next(i for i, text in enumerate(log) if text.startswith('INSERT INTO'))
    assert log[failed + 1] == 'ROLLBACK'
    assert log[failed + 2].startswith('DROP TABLE IF EXISTS')


def test_the_connection_cost_is_measured_apart(server: FakeServer, tmp_path: Path) -> None:
    """Fresh connections timed step by step, and the block fresh against kept."""
    run = _session(server, _plan(tmp_path, variants=(), connection_samples=2)).run()
    cost = run['details']['connection_cost']
    assert [sorted(sample) for sample in cost['connections']] == [
        ['close_s', 'connect_s', 'seconds', 'setup_s', 'statement_s']
    ] * 2
    assert (cost['statement'], cost['block'], cost['block_failures']) == ('SELECT 1', BLOCK.tag, 0)
    assert (len(cost['block_fresh_s']), len(cost['block_kept_s'])) == (2, 2)
    fresh = [log for log in server.sent if log[-1:] == ['SELECT 1']]
    assert len(fresh) == 2
    assert len(server.sent) == 1 + 1 + 2 + 2 + 1 + 1


def test_the_connection_block_falls_back_to_the_first(server: FakeServer, tmp_path: Path) -> None:
    """A capture without the named block still measures one."""
    plan = dataclasses.replace(
        _plan(tmp_path, variants=(), blocks=tuple(BLOCKS), connection_samples=1),
        connection_block='pages.none/page_1',
    )
    run = _session(server, plan).run()
    assert run['details']['connection_cost']['block'] == BLOCKS[0].tag


def test_the_connection_cost_counts_in_no_block_figure(server: FakeServer, tmp_path: Path) -> None:
    """The metrics are the passes' alone."""
    run = _session(server, _plan(tmp_path, variants=(), connection_samples=2)).run()
    assert sorted(run['metrics']) == [f'{RUN_KIND}.warm.baseline.search.x/count.wall_s']


def test_an_untimed_statement_that_fails_ends_the_session(
    server: FakeServer, tmp_path: Path
) -> None:
    """A set-up that fails would leave every later timing in doubt."""
    server.failing['(LIKE'] = FakeError('no such table')
    with pytest.raises(ProbeError, match='failed: no such table'):
        _session(server, _plan(tmp_path, variants=())).run()


def test_the_scratch_schema_is_dropped_after_a_failure(server: FakeServer, tmp_path: Path) -> None:
    """A session that stops leaves nothing behind."""
    server.failing['(LIKE'] = FakeError('no such table')
    with contextlib.suppress(ProbeError):
        _session(server, _plan(tmp_path, variants=())).run()
    assert server.sent[-1] == ['DROP SCHEMA IF EXISTS "bench_probe_scratch" CASCADE']


def test_a_failed_drop_does_not_hide_the_session_s_failure(
    server: FakeServer, tmp_path: Path
) -> None:
    """The failure that ended the session is raised, the drop's added to its notes."""
    server.failing['(LIKE'] = FakeError('no such table')
    server.failing['DROP SCHEMA'] = FakeError('connection refused')
    with pytest.raises(ProbeError, match='failed: no such table') as caught:
        _session(server, _plan(tmp_path, variants=())).run()
    assert caught.value.__notes__ == [
        'The scratch schema bench_probe_scratch was not dropped: the scratch schema: '
        '\'DROP SCHEMA IF EXISTS "bench_probe_scratch" CASCADE\' failed: connection refused'
    ]


def test_a_failed_drop_after_a_finished_session_is_raised(
    server: FakeServer, tmp_path: Path
) -> None:
    """With nothing else to report, the drop's own failure ends the session."""
    server.failing['DROP SCHEMA'] = FakeError('connection refused')
    with pytest.raises(ProbeError, match="CASCADE' failed: connection refused"):
        _session(server, _plan(tmp_path, variants=())).run()


def test_a_session_refuses_to_time_beside_the_other_server(
    server: FakeServer, tmp_path: Path
) -> None:
    """The two servers would compete for the machine."""
    server.other = True
    with pytest.raises(ProbeError, match="other brand's harness-owned server is running"):
        _session(server, _plan(tmp_path)).run()


def test_a_session_beside_the_other_server_records_it(server: FakeServer, tmp_path: Path) -> None:
    """Allowed for development, and said in the result."""
    server.other = True
    run = _session(server, _plan(tmp_path, beside_other_server=True)).run()
    assert run['details']['passes'][WARM][BASELINE]['other_server_running'] is True


def test_a_session_never_starts_its_server(server: FakeServer, tmp_path: Path) -> None:
    """A server that does not answer is refused, not started."""
    server.running = False
    with pytest.raises(ProbeError, match='is not running'):
        _session(server, _plan(tmp_path)).run()


def test_the_rows_of_each_unit_are_kept_once(server: FakeServer, tmp_path: Path) -> None:
    """One file per unit and variant, written on the unit's first execution."""
    _session(server, _plan(tmp_path)).run()
    kept = sorted(path.name for path in (tmp_path / 'scratch' / 'rows').iterdir())
    assert kept == sorted(
        kept_rows_name(key, part, variant)
        for key, part in (
            ('search.x/count#1', 'statement'),
            ('search.x/count#2', 'statement'),
            ('search.x/count#3', 'select'),
            ('search.x/count#6', 'statement'),
        )
        for variant in (BASELINE, VARIANT.name)
    )


def test_plans_are_recorded_once_per_statement_and_variant(
    server: FakeServer, tmp_path: Path
) -> None:
    """The build's insert has no plan; its SELECT alone does."""
    run = _session(server, _plan(tmp_path)).run()
    plans = run['details']['plans']
    assert {name: [entry['key'] for entry in entries] for name, entries in plans.items()} == {
        name: ['search.x/count#1', 'search.x/count#2', 'search.x/count#3', 'search.x/count#6']
        for name in (BASELINE, VARIANT.name)
    }


def test_the_run_is_of_its_own_kind_with_block_medians(server: FakeServer, tmp_path: Path) -> None:
    """One metric per block, pass and variant."""
    run = _session(server, _plan(tmp_path)).run()
    assert (run['kind'], sorted(run['metrics'])) == (
        RUN_KIND,
        [
            f'{RUN_KIND}.warm.baseline.search.x/count.wall_s',
            f'{RUN_KIND}.warm.random_page_cost_1_1.search.x/count.wall_s',
        ],
    )


def test_the_session_is_saved_beside_its_rows(server: FakeServer, tmp_path: Path) -> None:
    """The scratch directory holds the run whole even before the result file is written."""
    _session(server, _plan(tmp_path)).run()
    assert (tmp_path / 'scratch' / 'session.json').exists()


def test_a_block_s_total_leaves_out_a_build_s_select_alone() -> None:
    """The request issued the build, not its SELECT alone."""
    units = [
        {'part': 'statement', 'seconds': 1.0},
        {'part': 'build', 'seconds': 2.0},
        {'part': 'select', 'seconds': 4.0},
    ]
    assert block_seconds(units) == pytest.approx(3.0)


def test_a_session_s_metric_is_the_median_of_its_executions() -> None:
    """Each block's executions give one median per pass and variant."""
    passes = {
        WARM: {BASELINE: {'blocks': {'b': {'executions': [{'seconds': s} for s in (3, 1, 2)]}}}}
    }
    assert session_metrics(passes) == {f'{RUN_KIND}.warm.baseline.b.wall_s': 2.0}


def test_statements_are_counted_by_what_the_probe_does_with_them() -> None:
    """Every statement is counted, the refusals and those not replayed by reason."""
    assert statement_counts(BLOCKS) == {
        'kinds': {
            'build': 1,
            'locking_read': 1,
            'not_replayed': 5,
            'read': 2,
            'refused': 1,
            'write': 1,
        },
        'not_replayed': {'session_state': 5},
        'refused': {'temporary_table': 1},
    }


def test_a_kept_rows_file_name_has_no_directory() -> None:
    """A tag's slash would otherwise make a directory."""
    assert kept_rows_name('a.b/c#1', 'select', 'baseline') == 'a.b__c#1.select.baseline.jsonl'
