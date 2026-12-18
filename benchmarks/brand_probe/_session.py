"""Run a capture's statements on one server, cold and warm, and record what came back.

A **session** runs on one brand's server and becomes one run, of kind `RUN_KIND`, in the
label's result file. Its passes:

- **cold**: before each block the server is cold-started (`Target.cold_start`), and the
  block runs once, on a new connection, as the restart forces;
- **warm**: each block runs `WARMUP_EXECUTIONS` time untimed, then as many timed times
  as the web scenarios' warm figure rests on, without restarts, all on one connection
  opened for the pass and kept across its blocks, as the application keeps a worker's
  connection across requests;
- each **planner variant** of the brand runs as the warm pass does, its settings set for
  the session after the set-up statements.

The server must run in its memory scope with the budget it was started with
(``Target.memory_scope``): the session reads the scope before it starts, after every cold
start and at the end of every pass, stops when the scope does not hold the server to
the budget, and records the limit read and, per pass, the largest ``memory.peak`` seen.
Each cold start's figure that says whether it was cold (``Target.COLD_FIGURE``) is checked
against `SessionPlan.cold_start_limit`, and a start above it stops the session.

A connection is set up untimed when it opens
(`benchmarks.brand_probe._script.Script.setup`). A block's execution runs its units
(`benchmarks.brand_probe._script.Unit`) in order; on a kept connection it is followed,
untimed, by `benchmarks.brand_probe._script.Script.clean_up` and the rollback of any
transaction left open, so nothing reaches the next block. A unit's time is
`time.perf_counter` around its timed statements and, for a read, the fetch of every row;
the execution and the fetch are also recorded apart. A failed timed statement is
recorded as a ``timeout`` or an ``error``, with the error's class, and the block goes
on; one that broke its connection is marked ``connection_lost``, a new connection is
opened in its place, and the pass records it. A failed untimed statement ends the
session, since the method itself failed.

The scratch schema the builds write into is made by the session and marked as its own
(`benchmarks.brand_probe._script.ScratchSchema`); a schema of that name that exists
without the mark is refused, never dropped. The session drops the schema when it ends,
however it ends; when it ends by a failure, a failure to drop the schema is added to
that failure's notes rather than taking its place.

What a connection itself costs is measured apart, after the passes
(`Session.connection_cost`): `CONNECTION_SAMPLES` fresh connections, each opened, set
up, sent `TRIVIAL_STATEMENT` and closed, every step timed; and as many executions of one
small block (`CONNECTION_BLOCK`) first on a fresh connection, then again on the same
one. No block total includes it.

After the clock stops, the rows are canonicalized and checksummed
(`benchmarks.brand_probe._canonical.checksum_rows`). An execution whose rows and column
types equal, value by value, those of the previous execution of the same unit in the same
series takes that execution's checksums, which are the same by construction; the first
`KEPT_ROWS` canonical rows of each unit's first successful execution per variant are
written to the session's scratch directory for a comparison to show. After the passes,
each executed statement's plan is recorded once per variant
(`benchmarks.brand_probe._targets`): the summary in the result, the plans whole in the
scratch directory.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import statistics
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from benchmarks.brand_probe._canonical import checksum_rows
from benchmarks.brand_probe._catalog import ProbeKind
from benchmarks.brand_probe._script import SCRATCH_MARK_TABLE, Part, scratch_schema_statements
from benchmarks.brand_probe._targets import shorten_error
from benchmarks.memory_scope import ScopePeak
from benchmarks.results import new_run, portable

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from benchmarks.brand_probe._canonical import RowChecksums
    from benchmarks.brand_probe._catalog import ProbeBlock
    from benchmarks.brand_probe._script import Script, Unit
    from benchmarks.brand_probe._targets import Target

#: The kind of run a session records.
RUN_KIND = 'brand_probe'

#: The passes, in the order a session makes them.
COLD = 'cold'
WARM = 'warm'
PASSES = (COLD, WARM)

#: The name of the server as configured, beside the planner variants.
BASELINE = 'baseline'

#: Untimed executions of a block before its timed ones in a warm pass.
WARMUP_EXECUTIONS = 1

#: Canonical rows kept per unit for a comparison to show where two servers differ.
KEPT_ROWS = 1000

#: How a warm pass connects, as its result records: once per pass and variant, the
#: connection kept across its blocks.
WARM_CONNECTION = 'kept'

#: Fresh connections timed per session, and executions of the connection block on a
#: fresh connection and on a kept one.
CONNECTION_SAMPLES = 20

#: The block whose first execution on a fresh connection is set against its next
#: execution on the same connection, when the session runs it; otherwise the session's
#: first block is.
CONNECTION_BLOCK = 'pages.broad/page_1'

#: The statement a fresh connection's timing ends with.
TRIVIAL_STATEMENT = 'SELECT 1'


class ProbeError(Exception):
    """Raised when a session cannot run, or an untimed statement of its method fails."""


def require_running(target: Target) -> None:
    """Refuse a server that is not running, saying how to start it.

    Parameters:
        target: The session's server.

    Raises:
        ProbeError: If it is not running.
    """
    if not target.is_running():
        raise ProbeError(
            f'the harness-owned {target.brand} server is not running; start it '
            'first (a session restarts it for its cold pass, but never starts it)'
        )


@dataclass(frozen=True)
class Variant:
    """A planner variant: settings a session sets beside the server's configuration.

    Attributes:
        name: Its name in results.
        brand: The brand it applies to.
        settings: Each setting's name and value.
        passes: The passes it is timed in.
    """

    name: str
    brand: str
    settings: Mapping[str, str]
    passes: tuple[str, ...]


@dataclass(frozen=True)
class SessionPlan:
    """What a session runs.

    Attributes:
        blocks: The blocks, in capture order.
        passes: The passes to make, a subset of `PASSES`.
        repetitions: Timed executions of each block in a warm pass.
        variants: The planner variants of the session's brand.
        scratch_dir: Where kept rows and whole plans are written.
        beside_other_server: Whether to run although the other brand's server is running,
            which a timed session must not.
        warmups: Untimed executions of each block before its timed ones in a warm pass.
        kept_rows: Canonical rows kept per unit.
        connection_samples: Fresh connections timed, and executions of the connection
            block on each kind of connection; 0 measures no connection cost.
        connection_block: The tag of the block the connection cost executes, when the
            plan's blocks hold it.
        context: Entries the run's details start with: what the session was given.
        cold_start_limit: The largest value of the target's ``COLD_FIGURE`` a cold start
            may report, or None to record it unchecked.
    """

    blocks: Sequence[ProbeBlock]
    passes: tuple[str, ...]
    repetitions: int
    variants: tuple[Variant, ...]
    scratch_dir: Path
    beside_other_server: bool = False
    warmups: int = WARMUP_EXECUTIONS
    kept_rows: int = KEPT_ROWS
    connection_samples: int = CONNECTION_SAMPLES
    connection_block: str = CONNECTION_BLOCK
    context: Mapping[str, Any] = field(default_factory=dict)
    cold_start_limit: int | None = None


@dataclass
class _Previous:
    """The last execution of one unit in a series, for reusing its checksums."""

    signature: tuple[tuple[str, Any], ...]
    rows: Any
    checksums: RowChecksums


@dataclass
class _Link:
    """An open connection, a cursor on it, and the settings it was set up with."""

    connection: Any
    cursor: Any
    settings: Mapping[str, str]


@dataclass
class _Connections:
    """What a pass's connections did, for its result."""

    opened: int = 0
    reconnected: list[dict[str, Any]] = field(default_factory=list)
    rolled_back: list[str] = field(default_factory=list)

    def record(self) -> dict[str, Any]:
        """Return the pass's ``connections`` entry.

        Returns:
            The connections opened, each reconnection (the block, the unit and the error
            that broke the connection), and the blocks after whose execution a transaction
            was found open and rolled back.
        """
        return {
            'opened': self.opened,
            'reconnected': self.reconnected,
            'transactions_rolled_back': self.rolled_back,
        }


def kept_rows_name(key: str, part: str, variant: str) -> str:
    """Name the file a unit's kept rows are written to.

    Parameters:
        key: The statement's key, ``<tag>#<position>``.
        part: The unit's part.
        variant: The variant it ran under.

    Returns:
        A file name under the scratch directory's ``rows`` directory.
    """
    return f'{key.replace("/", "__")}.{part}.{variant}.jsonl'


def block_seconds(units: Sequence[Mapping[str, Any]]) -> float:
    """Return a block execution's total: every unit's time but a build's ``SELECT`` alone.

    Parameters:
        units: The execution's unit records.

    Returns:
        The seconds of the units the request itself issued.
    """
    return sum(float(unit['seconds']) for unit in units if unit['part'] != Part.SELECT.value)


@dataclass
class Session:
    """One session on one server.

    Attributes:
        target: The server.
        script: What is sent on its brand.
        plan: What to run.
    """

    target: Target
    script: Script
    plan: SessionPlan
    _previous: dict[tuple[str, str], _Previous] = field(default_factory=dict)
    _kept: set[str] = field(default_factory=set)

    def require_alone(self) -> bool:
        """Refuse to time while the other brand's owned server is running.

        Returns:
            Whether the other server is running, which is allowed only when the plan
            says so.

        Raises:
            ProbeError: If it runs and the plan does not allow it.
        """
        running = self.target.other_running()
        if running and not self.plan.beside_other_server:
            raise ProbeError(
                "the other brand's harness-owned server is running; stop it first, since "
                'the two would compete for the machine during the timings'
            )
        return running

    def _untimed(self, cursor: Any, texts: Sequence[str], what: str) -> None:
        """Send statements outside the clock; a failure ends the session."""
        for text in texts:
            try:
                cursor.execute(text)
            except self.target.errors as error:
                raise ProbeError(f'{what}: {text[:300]!r} failed: {error}') from error

    def _checksums(self, unit: Unit, variant: str, description: Any, rows: Any) -> RowChecksums:
        """Checksum a unit's rows, reusing the previous execution's where they are equal."""
        key = (unit.statement.key, unit.part.value)
        signature = tuple((str(column[0]), column[1]) for column in description)
        previous = self._previous.get(key)
        if previous is not None and previous.signature == signature and previous.rows == rows:
            return previous.checksums
        name = kept_rows_name(unit.statement.key, unit.part.value, variant)
        keep = self.plan.kept_rows if name not in self._kept else 0
        checksums, kept = checksum_rows(rows, self.target.column_classes(description), keep=keep)
        if keep > 0:
            directory = self.plan.scratch_dir / 'rows'
            directory.mkdir(parents=True, exist_ok=True)
            (directory / name).write_text(''.join(f'{row}\n' for row in kept), encoding='utf-8')
            self._kept.add(name)
        self._previous[key] = _Previous(signature, rows, checksums)
        return checksums

    def execute_unit(self, link: _Link, unit: Unit, variant: str) -> dict[str, Any]:
        """Execute one unit and record it.

        Parameters:
            link: The block's connection.
            unit: The unit.
            variant: The variant the connection was set up for.

        Returns:
            The statement's key, the part, the outcome (``ok``, ``timeout`` or
            ``error``), and the seconds. A success adds ``execute_s``, the timed
            statements' execution, and ``fetch_s``, the fetch of every row (zero when
            the unit fetches nothing), which sum to the seconds; for a build, the rows
            inserted; for a fetch, the row count and the two checksums. A failure adds
            the error, its class (``error_class``), and ``connection_lost`` when it
            broke the connection, which is then not sent the unit's recovery.

        Raises:
            ProbeError: If an untimed statement fails.
        """
        cursor = link.cursor
        self._untimed(cursor, unit.before, unit.statement.key)
        counts = []
        rows = None
        started = time.perf_counter()
        try:
            for text in unit.timed:
                cursor.execute(text)
                counts.append(cursor.rowcount)
            executed = time.perf_counter()
            if unit.fetch:
                rows = cursor.fetchall()
            fetched = time.perf_counter()
        except self.target.errors as error:
            elapsed = time.perf_counter() - started
            failed: dict[str, Any] = {
                'key': unit.statement.key,
                'part': unit.part.value,
                'outcome': self.target.failure(error),
                'seconds': elapsed,
                'error': shorten_error(error),
                'error_class': self.target.error_class(error),
            }
            if self.target.broken(link.connection):
                failed['connection_lost'] = True
            else:
                self._untimed(cursor, unit.recover, f'{unit.statement.key} recovery')
            return failed
        description = cursor.description if unit.fetch else None
        self._untimed(cursor, unit.after, unit.statement.key)
        record: dict[str, Any] = {
            'key': unit.statement.key,
            'part': unit.part.value,
            'outcome': 'ok',
            'seconds': fetched - started,
            'execute_s': executed - started,
            'fetch_s': fetched - executed,
        }
        if unit.part is Part.BUILD:
            record['inserted'] = counts[0]
        if rows is not None:
            checksums = self._checksums(unit, variant, description, rows)
            record.update(
                {
                    'rows': checksums.rows,
                    'ordered': checksums.ordered,
                    'multiset': checksums.multiset,
                }
            )
        return record

    def _open(self, settings: Mapping[str, str], what: str) -> _Link:
        """Open a new connection and set it up untimed.

        Parameters:
            settings: A planner variant's settings, empty for the server as configured.
            what: What the connection is for, to name in an error.

        Returns:
            The connection and a cursor on it.

        Raises:
            ProbeError: If the set-up fails; the connection is closed first.
        """
        connection = self.target.connect()
        cursor = connection.cursor()
        try:
            self._untimed(cursor, self.script.setup(settings), f'{what} set-up')
        except ProbeError:
            self._close(_Link(connection, cursor, settings))
            raise
        return _Link(connection, cursor, settings)

    def _close(self, link: _Link) -> None:
        """Close a connection, a broken one included."""
        with contextlib.suppress(*self.target.errors):
            link.cursor.close()
        with contextlib.suppress(*self.target.errors):
            link.connection.close()

    def run_block(
        self, block: ProbeBlock, variant: Variant | None, link: _Link
    ) -> tuple[list[dict[str, Any]], _Link]:
        """Execute a block once on a connection.

        Parameters:
            block: The block.
            variant: The planner variant, or None for the server as configured.
            link: The connection, set up for the variant.

        Returns:
            Each unit's record, in order; and the connection the block ended on, a new
            one set up as the old was when a unit broke it.
        """
        name = BASELINE if variant is None else variant.name
        records = []
        for unit in self.script.block_units(block):
            record = self.execute_unit(link, unit, name)
            records.append(record)
            if record.get('connection_lost', False):
                self._close(link)
                link = self._open(link.settings, block.tag)
        return records, link

    def clean_up(self, link: _Link, block: ProbeBlock) -> bool:
        """Leave a kept connection as it was before a block's execution, untimed.

        Parameters:
            link: The connection.
            block: The block just executed.

        Returns:
            Whether a transaction was found open, and rolled back. A server that cannot
            say (`Target.transaction_open`) is always sent the rollback, and the answer is
            False.
        """
        found = self.target.transaction_open(link.connection)
        texts = self.script.clean_up(block)
        if found is not False:
            texts = ('ROLLBACK', *texts)
        self._untimed(link.cursor, texts, f'{block.tag} clean-up')
        return found is True

    def run_pass(self, pass_name: str, variant: Variant | None) -> dict[str, Any]:
        """Make one pass over the plan's blocks.

        Parameters:
            pass_name: `COLD` or `WARM`.
            variant: The planner variant, or None for the server as configured.

        Returns:
            When it started, the load average then, whether the other server was running,
            what its connections did (`_Connections.record`), its memory scope
            (`benchmarks.memory_scope.ScopePeak.record`: in a cold pass the largest peak
            of the scopes it was read in, each read last just before its restart), and
            per block its cold start (cold pass) and its timed executions, each with its
            units and its total (`block_seconds`).

        Raises:
            ProbeError: If a cold start was not cold (`check_cold_start`).
            ServerError: If the server is not held to its budget, before or after a cold
                start or at the end of the pass.
        """
        record: dict[str, Any] = {
            'started_at': datetime.datetime.now(datetime.UTC).isoformat(timespec='seconds'),
            'load_average_1m': os.getloadavg()[0],
            'other_server_running': self.require_alone(),
            'blocks': {},
        }
        settings = {} if variant is None else variant.settings
        connections = _Connections()
        scope = ScopePeak(self.target.memory_scope())
        link: _Link | None = None
        try:
            for block in self.plan.blocks:
                self._previous.clear()
                entry: dict[str, Any] = {'executions': []}
                if pass_name == COLD:
                    # A restart begins a new scope, so the old one's peak is read first.
                    scope.add(self.target.memory_scope())
                    entry['cold_start'] = self.target.cold_start()
                    scope.add(self.target.memory_scope())
                    self.check_cold_start(block.tag, entry['cold_start'])
                    timed = [True]
                else:
                    timed = [False] * self.plan.warmups + [True] * self.plan.repetitions
                if link is None:
                    link = self._open(settings, block.tag)
                    connections.opened += 1
                for recorded in timed:
                    units, link = self.run_block(block, variant, link)
                    for unit in units:
                        if unit.get('connection_lost', False):
                            connections.opened += 1
                            connections.reconnected.append(
                                {
                                    'block': block.tag,
                                    'key': unit['key'],
                                    'part': unit['part'],
                                    'error': unit['error'],
                                }
                            )
                    if pass_name != COLD and self.clean_up(link, block):
                        connections.rolled_back.append(block.tag)
                    if recorded:
                        entry['executions'].append(
                            {'seconds': block_seconds(units), 'units': units}
                        )
                if pass_name == COLD:
                    self._close(link)
                    link = None
                record['blocks'][block.tag] = entry
        finally:
            if link is not None:
                self._close(link)
        self._previous.clear()
        scope.add(self.target.memory_scope())
        record['connections'] = connections.record()
        record['memory_scope'] = scope.record()
        return record

    def check_cold_start(self, tag: str, cold_start: Mapping[str, Any]) -> None:
        """Stop the session when a cold start was not cold.

        Parameters:
            tag: The block the start came before.
            cold_start: What the target's ``cold_start`` returned.

        Raises:
            ProbeError: If the plan has a limit and the target's ``COLD_FIGURE`` exceeds
                it; the message names the figure, its value and the limit.
        """
        limit = self.plan.cold_start_limit
        name = self.target.COLD_FIGURE
        value = int(cold_start[name])
        if limit is not None and value > limit:
            raise ProbeError(
                f'the cold start before {tag} was not cold: {name} is {value}, above the '
                f'limit of {limit} that scenarios/brand_probe.toml sets'
            )

    def connection_cost(self) -> dict[str, Any]:
        """Measure what a fresh connection costs, apart from every block's timing.

        Returns:
            The trivial statement; per fresh connection the seconds to connect, to set
            up, to send `TRIVIAL_STATEMENT` and fetch its row, to close, and in all; the
            connection block's tag; per sample, the block's total (`block_seconds`) on a
            fresh connection's first execution and on the same connection's second; and
            the count of those executions' units that failed.

        Raises:
            ProbeError: If a fresh connection fails, or an untimed statement does.
        """
        samples = [self._fresh_connection() for _ in range(self.plan.connection_samples)]
        block = next(
            (b for b in self.plan.blocks if b.tag == self.plan.connection_block),
            self.plan.blocks[0],
        )
        fresh, kept = [], []
        failures = 0
        self._previous.clear()
        for _ in range(self.plan.connection_samples):
            link = self._open({}, block.tag)
            try:
                first, link = self.run_block(block, None, link)
                self.clean_up(link, block)
                second, link = self.run_block(block, None, link)
                self.clean_up(link, block)
            finally:
                self._close(link)
            fresh.append(block_seconds(first))
            kept.append(block_seconds(second))
            failures += sum(unit['outcome'] != 'ok' for unit in (*first, *second))
        self._previous.clear()
        return {
            'statement': TRIVIAL_STATEMENT,
            'connections': samples,
            'block': block.tag,
            'block_fresh_s': fresh,
            'block_kept_s': kept,
            'block_failures': failures,
        }

    def _fresh_connection(self) -> dict[str, float]:
        """Open, set up, use once and close one connection, timing each step."""
        started = time.perf_counter()
        connection = self.target.connect()
        connected = time.perf_counter()
        try:
            cursor = connection.cursor()
            for text in self.script.setup({}):
                cursor.execute(text)
            set_up = time.perf_counter()
            cursor.execute(TRIVIAL_STATEMENT)
            cursor.fetchall()
            answered = time.perf_counter()
            cursor.close()
        except self.target.errors as error:
            with contextlib.suppress(*self.target.errors):
                connection.close()
            raise ProbeError(f'a fresh connection failed: {error}') from error
        connection.close()
        closed = time.perf_counter()
        return {
            'connect_s': connected - started,
            'setup_s': set_up - connected,
            'statement_s': answered - set_up,
            'close_s': closed - answered,
            'seconds': closed - started,
        }

    def record_plans(self, variant: Variant | None) -> list[dict[str, Any]]:
        """Record each executed statement's plan once, on one connection kept across blocks.

        Parameters:
            variant: The planner variant, or None for the server as configured.

        Returns:
            Per unit that has a plan: its key and part, and the plan's summary or the
            error that stopped it. The plans whole are appended to ``plans.jsonl`` in the
            scratch directory.
        """
        name = BASELINE if variant is None else variant.name
        settings = {} if variant is None else variant.settings
        summaries = []
        self.plan.scratch_dir.mkdir(parents=True, exist_ok=True)
        link = self._open(settings, 'plans')
        try:
            with (self.plan.scratch_dir / 'plans.jsonl').open('a', encoding='utf-8') as whole:
                for block in self.plan.blocks:
                    for unit in self.script.block_units(block):
                        if unit.plan is None:
                            continue
                        entry, full = self._plan_unit(link, unit, unit.plan)
                        summaries.append(entry)
                        if entry.get('connection_lost', False):
                            self._close(link)
                            link = self._open(settings, block.tag)
                        if full is not None:
                            line = {**entry, 'variant': name, 'plan': full}
                            whole.write(json.dumps(line, default=str) + '\n')
                    self.clean_up(link, block)
        finally:
            self._close(link)
        return summaries

    def _plan_unit(
        self, link: _Link, unit: Unit, text: str
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Record one unit's plan, inside the unit's own untimed statements.

        Parameters:
            link: A connection set up for the block.
            unit: The unit.
            text: The statement to plan.

        Returns:
            The unit's key, part and outcome with the plan's summary or the error, and
            ``connection_lost`` when the failure broke the connection; and the plan
            whole, or None when planning failed.
        """
        cursor = link.cursor
        entry: dict[str, Any] = {'key': unit.statement.key, 'part': unit.part.value}
        self._untimed(cursor, unit.before, unit.statement.key)
        try:
            summary, full = self.target.explain(cursor, text)
        except self.target.errors as error:
            entry.update({'outcome': self.target.failure(error), 'error': shorten_error(error)})
            if self.target.broken(link.connection):
                entry['connection_lost'] = True
            else:
                self._untimed(cursor, unit.recover, f'{unit.statement.key} recovery')
            return entry, None
        self._untimed(cursor, unit.after, unit.statement.key)
        entry.update({'outcome': 'ok', 'summary': summary})
        return entry, full

    def run(self) -> dict[str, Any]:
        """Run the session: the scratch schema, the passes, the variants and the plans.

        Returns:
            The run, of kind `RUN_KIND`: its metrics are each pass's and variant's block
            medians (``brand_probe.<pass>.<variant>.<tag>.wall_s``); its details hold
            the passes, the connection cost, the plans, the memory scope read when the
            session began, the cold-start limit, and what the session ran with. It is
            also written, after every pass, to ``session.json`` in the scratch directory.

        Raises:
            ProbeError: If the server is not running, the other brand's is and the plan
                does not allow it, the scratch schema exists without the probe's mark, a
                cold start was not cold, or an untimed statement fails.
            ServerError: If the server is not held to its budget at any reading.
        """
        require_running(self.target)
        self.require_alone()
        memory = self.target.memory_scope()
        run = new_run(RUN_KIND)
        details = run['details']
        variants = [variant for variant in self.plan.variants if variant.brand == self.target.brand]
        details.update(self.plan.context)
        details.update(
            {
                'brand': self.target.brand,
                'memory_scope': {
                    'cgroup': memory.cgroup,
                    'memory_max_bytes': memory.memory_max,
                    'swap_max_bytes': memory.swap_max,
                },
                'cold_start_limit': {
                    'figure': self.target.COLD_FIGURE,
                    'limit': self.plan.cold_start_limit,
                },
                'passes': {},
                'plans': {},
                'session_setup': {BASELINE: list(self.script.setup({}))},
                'variants': {variant.name: dict(variant.settings) for variant in variants},
                'repetitions': self.plan.repetitions,
                'warmups': self.plan.warmups,
                'warm_connection': WARM_CONNECTION,
                'kept_rows': self.plan.kept_rows,
                'scratch_dir': str(self.plan.scratch_dir),
            }
        )
        for variant in variants:
            details['session_setup'][variant.name] = list(self.script.setup(variant.settings))
        self.plan.scratch_dir.mkdir(parents=True, exist_ok=True)
        self.make_scratch_schema()
        try:
            self._run_passes(run, variants)
        except BaseException as error:
            self._drop_scratch_schema(error)
            raise
        self._drop_scratch_schema(None)
        run['metrics'] = session_metrics(details['passes'])
        self._save(run)
        return run

    def _run_passes(self, run: dict[str, Any], variants: Sequence[Variant]) -> None:
        """Make the passes, measure the connection cost and record the plans, into a run.

        Parameters:
            run: The run, whose details receive the passes, the cost and the plans.
            variants: The planner variants of the session's brand.
        """
        details = run['details']
        for pass_name in self.plan.passes:
            details['passes'].setdefault(pass_name, {})[BASELINE] = self.run_pass(pass_name, None)
            self._save(run)
            for variant in variants:
                if pass_name in variant.passes:
                    details['passes'][pass_name][variant.name] = self.run_pass(pass_name, variant)
                    self._save(run)
        if self.plan.connection_samples > 0 and len(self.plan.blocks) > 0:
            details['connection_cost'] = self.connection_cost()
            self._save(run)
        details['plans'][BASELINE] = self.record_plans(None)
        for variant in variants:
            details['plans'][variant.name] = self.record_plans(variant)

    def make_scratch_schema(self) -> None:
        """Make the scratch schema, marked as the probe's, on a connection of its own.

        A schema of the name that holds the probe's mark is dropped and made again; one
        that does not is left alone, as is everything when the check itself fails or the
        schema cannot be created. Once the schema is made, a failure to mark it drops it
        again (`Session._drop_scratch_schema`), so no schema without the mark is left
        behind.

        Raises:
            ProbeError: If a schema of the name exists without the mark, or a statement
                fails.
        """
        name = self.script.scratch_schema
        scratch = scratch_schema_statements(self.script.dialect, name)
        with (
            contextlib.closing(self.target.connect()) as connection,
            contextlib.closing(connection.cursor()) as cursor,
        ):
            if self._count(cursor, scratch.exists, (name,)) > 0:
                if self._count(cursor, scratch.marked, (name, SCRATCH_MARK_TABLE)) == 0:
                    raise ProbeError(
                        f'the scratch schema {name} exists and is not one the probe made '
                        f'(it has no table {SCRATCH_MARK_TABLE}); a session drops its '
                        'scratch schema when it ends, so name another with --scratch-schema'
                    )
                self._untimed(cursor, (scratch.drop,), 'the scratch schema')
            schema, *rest = scratch.create
            # A schema whose creation failed may be another's, so it is never dropped.
            self._untimed(cursor, (schema,), 'the scratch schema')
            try:
                self._untimed(cursor, rest, 'the scratch schema')
            except BaseException as error:
                self._drop_scratch_schema(error)
                raise

    def _count(self, cursor: Any, text: str, parameters: tuple[str, ...]) -> int:
        """Run a counting query outside the clock and return its count."""
        try:
            cursor.execute(text, parameters)
            return int(cursor.fetchall()[0][0])
        except self.target.errors as error:
            raise ProbeError(f'{text!r} failed: {error}') from error

    def _drop_scratch_schema(self, failure: BaseException | None) -> None:
        """Drop the scratch schema on a connection of its own, as the session ends.

        Parameters:
            failure: What ended the session, or None when it finished. A failure to drop
                the schema is then added to that failure's notes instead of raised, so the
                session's own failure is the one reported.

        Raises:
            ProbeError: If the session finished and the drop fails.
        """
        drop = scratch_schema_statements(self.script.dialect, self.script.scratch_schema).drop
        caught: tuple[type[BaseException], ...] = (ProbeError, *self.target.errors)
        try:
            with (
                contextlib.closing(self.target.connect()) as connection,
                contextlib.closing(connection.cursor()) as cursor,
            ):
                self._untimed(cursor, (drop,), 'the scratch schema')
        except caught as error:
            if failure is None:
                if isinstance(error, ProbeError):
                    raise
                raise ProbeError(f'the scratch schema could not be dropped: {error}') from error
            failure.add_note(
                f'The scratch schema {self.script.scratch_schema} was not dropped: {error}'
            )

    def _save(self, run: Mapping[str, Any]) -> None:
        """Write the run so far to ``session.json`` in the scratch directory."""
        path = self.plan.scratch_dir / 'session.json'
        path.write_text(
            json.dumps(portable(dict(run)), indent=1, default=str) + '\n', encoding='utf-8'
        )


def session_metrics(passes: Mapping[str, Mapping[str, Mapping[str, Any]]]) -> dict[str, float]:
    """Return a session's metrics: each block's median total per pass and variant.

    Parameters:
        passes: The ``passes`` of a run's details.

    Returns:
        ``brand_probe.<pass>.<variant>.<tag>.wall_s``: the median of the block's timed
        executions' totals, over every unit whatever its outcome. This summarizes one
        session; a comparison of two brands reads the details instead, and counts only
        the statements whose rows are equal on both.
    """
    metrics = {}
    for pass_name, variants in passes.items():
        for variant, record in variants.items():
            for tag, block in record['blocks'].items():
                totals = [float(execution['seconds']) for execution in block['executions']]
                if len(totals) > 0:
                    metrics[f'{RUN_KIND}.{pass_name}.{variant}.{tag}.wall_s'] = statistics.median(
                        totals
                    )
    return metrics


def statement_counts(blocks: Sequence[ProbeBlock]) -> dict[str, Any]:
    """Count a session's statements by what the probe does with them.

    Parameters:
        blocks: The blocks.

    Returns:
        Statements per kind, the statements not replayed per reason, and the refusals per
        reason.
    """
    kinds: dict[str, int] = {}
    not_replayed: dict[str, int] = {}
    refused: dict[str, int] = {}
    for block in blocks:
        for statement in block.statements:
            kinds[statement.kind.value] = kinds.get(statement.kind.value, 0) + 1
            reason = str(statement.translation.reason)
            if statement.kind is ProbeKind.NOT_REPLAYED:
                not_replayed[reason] = not_replayed.get(reason, 0) + 1
            elif statement.kind is ProbeKind.REFUSED:
                refused[reason] = refused.get(reason, 0) + 1
    return {
        'kinds': dict(sorted(kinds.items())),
        'not_replayed': dict(sorted(not_replayed.items())),
        'refused': dict(sorted(refused.items())),
    }
