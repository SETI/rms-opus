"""Set sessions of the two brands side by side and judge each statement's rows.

**Sessions.** Only sessions of one capture, one copy directory, one verified dump, one
text profile, one way of connecting and one memory limit read from the servers' scopes
are compared, and among them PostgreSQL sessions of one database and text collation,
whose planner variants of one name set the same settings, and MySQL sessions of one MySQL
copy and one buffer pool size (`check_sessions`).

**Verdicts.** A statement's rows are judged per part (a read's rows, or a build's
``SELECT`` alone) and per PostgreSQL variant, over every successful execution of every
MySQL session (the server as configured) and every PostgreSQL session (under the
variant):

- ``equal``: every execution returned the same rows in the same order;
- ``equal_unordered``: the same multiset of rows, in orders that differ, with the reason
  the statement gives: ``no_order_by`` (none at its top level), ``order_may_differ`` (the
  translator flagged the order, `benchmarks.pg_dialect.FLAG_ORDER`), or ``neither``, which
  is a finding;
- ``different``: the multisets differ, with whether the statement has a ``LIMIT``, since a
  limit on an order that is not total may pick different rows;
- ``error`` or ``timeout``: an execution failed on one side or both, in some pass; in a
  pass where none failed the verdict is the rows' (`Verdict.verdict_in`);
- ``missing``: one brand has no successful execution of it at all, or, in one pass, one
  brand executed it there and the other did not;
- ``not_run``: in one pass, neither brand executed it there; such a unit is neither
  counted nor timed in that pass.

A brand whose own executions disagree is named as ``unstable``. A build is compared when
its ``SELECT`` is, its executions succeeded, and both brands inserted the same number of
rows; its verdict is otherwise ``different``. `verdict_counts` counts the statements per
verdict in each pass and variant. Which statements are timed, and how, is
`benchmarks.brand_probe._timings`'s.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from benchmarks.brand_probe._script import MYSQL, POSTGRESQL, Part
from benchmarks.brand_probe._session import BASELINE, PASSES, RUN_KIND
from benchmarks.pg_dialect import FLAG_ORDER
from benchmarks.results import ResultError, load_result, pinned_settings

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path

#: The verdicts whose statements are timed for comparison.
COMPARABLE = frozenset({'equal', 'equal_unordered'})

#: The verdict in a pass of a unit neither brand executed in it (`Verdict.verdict_in`).
NOT_RUN = 'not_run'

#: What every session must record to be compared.
REQUIRED_DETAILS = (
    'capture_sha256',
    'copy',
    'profile_sha256',
    'warm_connection',
    'database',
    'text_collation',
    'memory_scope',
    'cold_start_limit',
)

#: The details every session of a comparison must share.
SHARED_DETAILS = ('capture_sha256', 'copy', 'profile_sha256', 'warm_connection')

#: The detail naming the loads of the verified copy a session timed: their completion
#: records, by copy, as the copy's verification recorded them
#: (`benchmarks.brand_copy.VerifiedCopy.loads`). Each names the dump it loaded.
VERIFIED_LOADS = 'verified_loads'

#: The details the PostgreSQL sessions of a comparison must share, with their names in a
#: refusal: the database timed and how its text sorts. A MySQL session records the
#: database whose verification it read, which says nothing about the schema it timed.
POSTGRESQL_SHARED_DETAILS = (('database', 'database'), ('text_collation', 'text collation'))


@dataclass(frozen=True)
class SessionRun:
    """One session: one run of kind `RUN_KIND` in a result file.

    Attributes:
        path: The result file.
        index: The run's place among the file's runs, from 0.
        brand: The brand it ran on.
        details: The run's details.
        started_at: When it started.
        load_average_1m: The load average then.
        settings: The `benchmarks.results.PINNED_SERVER_SETTINGS` its file's environment
            records, each None where it records none.
    """

    path: Path
    index: int
    brand: str
    details: Mapping[str, Any]
    started_at: str
    load_average_1m: float
    settings: Mapping[str, Any] = field(default_factory=dict)

    @property
    def name(self) -> str:
        """The file's name and, for a file of several sessions, the run's place."""
        return f'{self.path.name}[{self.index}]'


def load_sessions(paths: Sequence[Path]) -> list[SessionRun]:
    """Read every session from result files.

    Parameters:
        paths: The files.

    Returns:
        Each file's `RUN_KIND` runs, in file order.

    Raises:
        ResultError: If a file holds no session, or a session's brand is neither brand.
    """
    sessions = []
    for path in paths:
        content = load_result(path)
        found = [
            (index, run) for index, run in enumerate(content['runs']) if run['kind'] == RUN_KIND
        ]
        if len(found) == 0:
            raise ResultError(f'{path} holds no {RUN_KIND} run')
        for index, run in found:
            brand = run['details'].get('brand')
            if brand not in (MYSQL, POSTGRESQL):
                raise ResultError(f'{path} run {index} has brand {brand!r}')
            sessions.append(
                SessionRun(
                    path=path,
                    index=index,
                    brand=str(brand),
                    details=run['details'],
                    started_at=str(run.get('started_at', '')),
                    load_average_1m=float(run.get('load_average_1m', 0.0)),
                    settings=pinned_settings(content['environment']),
                )
            )
    return sessions


def _one(sessions: Sequence[SessionRun], value: Any, what: str) -> None:
    """Refuse sessions that give more than one value of something.

    Parameters:
        sessions: The sessions.
        value: Returns a session's value.
        what: What the value is, for the error.

    Raises:
        ResultError: If the sessions give two values or more, each named.
    """
    values = {str(value(session)) for session in sessions}
    if len(values) > 1:
        raise ResultError(f'the sessions differ in {what}: {sorted(values)}')


def check_sessions(sessions: Sequence[SessionRun]) -> None:
    """Refuse sessions that do not measure the same thing the same way.

    Parameters:
        sessions: The sessions.

    Raises:
        ResultError: If either brand has no session; a session lacks a detail of
            `REQUIRED_DETAILS`; the sessions name two captures, two copy directories,
            two profiles, two ways of connecting in a warm pass, or two memory limits;
            the PostgreSQL sessions timed two databases or two text collations, or name
            two settings of one planner variant; the MySQL sessions timed two MySQL
            copies, or ran with two buffer pool sizes (a session whose file records none
            beside one whose file records one included); or the sessions timed two verified dumps (`dump_identity`), or some
            record which dump they timed and others do not.
    """
    for brand in (MYSQL, POSTGRESQL):
        if not any(session.brand == brand for session in sessions):
            raise ResultError(f'no {brand} session was given')
    for session in sessions:
        missing = [key for key in REQUIRED_DETAILS if key not in session.details]
        if len(missing) > 0:
            raise ResultError(
                f'{session.name} records no {", ".join(missing)}, which a comparison needs'
            )
    for key in SHARED_DETAILS:
        _one(sessions, lambda session, key=key: session.details[key], key)
    postgresql = [session for session in sessions if session.brand == POSTGRESQL]
    for key, what in POSTGRESQL_SHARED_DETAILS:
        _one(postgresql, lambda session, key=key: session.details[key], what)
    _one(
        sessions,
        lambda session: session.details['memory_scope']['memory_max_bytes'],
        'memory limit (memory.max of the server scope, in bytes)',
    )
    mysql = [session for session in sessions if session.brand == MYSQL]
    _one(mysql, lambda session: session.details.get('mysql_copy'), 'the MySQL copy timed')
    _one(mysql, lambda session: sorted(session.settings.items()), 'the MySQL server settings')
    names = {name for session in postgresql for name in session.details.get('variants', {})}
    for name in sorted(names):
        holding = [s for s in postgresql if name in s.details.get('variants', {})]
        _one(
            holding,
            lambda session, name=name: sorted(session.details['variants'][name].items()),
            f'the settings of variant {name}',
        )
    unrecorded = [session.name for session in sessions if dump_identity(session) is None]
    if 0 < len(unrecorded) < len(sessions):
        raise ResultError(
            f'{", ".join(unrecorded)} record no {VERIFIED_LOADS}, so which verified dump '
            'they timed is unknown, while the other sessions record theirs; compare '
            'sessions that all record it, or that all predate it'
        )
    _one(sessions, dump_identity, 'the verified dump timed (dump fingerprint)')


def dump_identity(session: SessionRun) -> str | None:
    """Return the dump a session's verified copy was loaded from.

    Parameters:
        session: The session.

    Returns:
        The dump fingerprints the completion records of `VERIFIED_LOADS` name, joined,
        which a clean verification makes one; None for a session that records none.
    """
    if VERIFIED_LOADS not in session.details:
        return None
    loads = session.details[VERIFIED_LOADS].values()
    dumps = {json.dumps(load.get('dump'), sort_keys=True) for load in loads if load is not None}
    return ','.join(sorted(dumps))


@dataclass(frozen=True)
class Observation:
    """One execution of one unit in one session.

    Attributes:
        session: The session's place among those given.
        brand: Its brand.
        pass_name: The pass.
        variant: The variant.
        tag: The block's tag.
        execution: The execution's place among the block's in the pass.
        record: The unit's record.
    """

    session: int
    brand: str
    pass_name: str
    variant: str
    tag: str
    execution: int
    record: Mapping[str, Any]

    @property
    def unit(self) -> tuple[str, str]:
        """The unit: its statement's key and its part."""
        return str(self.record['key']), str(self.record['part'])

    @property
    def ok(self) -> bool:
        """Whether the unit succeeded."""
        return bool(self.record['outcome'] == 'ok')


def observations(sessions: Sequence[SessionRun]) -> list[Observation]:
    """Flatten every session's executions into one list.

    Parameters:
        sessions: The sessions.

    Returns:
        One observation per unit per execution.
    """
    found: list[Observation] = []
    for number, session in enumerate(sessions):
        for pass_name, variants in session.details['passes'].items():
            for variant, record in variants.items():
                for tag, block in record['blocks'].items():
                    for execution, entry in enumerate(block['executions']):
                        found.extend(
                            Observation(
                                number, session.brand, pass_name, variant, tag, execution, unit
                            )
                            for unit in entry['units']
                        )
    return found


@dataclass(frozen=True)
class Failure:
    """The executions of a unit that failed.

    Attributes:
        kinds: Per pass in which one failed, ``error`` when any failure there was an
            error, else ``timeout``.
        brands: The brands on which one failed.
        error: The first failure's error.
    """

    kinds: Mapping[str, str]
    brands: tuple[str, ...]
    error: str | None

    @property
    def kind(self) -> str:
        """``error`` when any failure was an error, else ``timeout``."""
        return 'error' if 'error' in self.kinds.values() else 'timeout'

    @property
    def passes(self) -> tuple[str, ...]:
        """The passes in which one failed."""
        return tuple(sorted(self.kinds))


def _kind(outcomes: Iterable[str]) -> str:
    """Return ``error`` when any outcome is an error, else ``timeout``."""
    return 'error' if 'error' in set(outcomes) else 'timeout'


def failure_of(found: Iterable[Observation]) -> Failure | None:
    """Summarize the failed executions among some.

    Parameters:
        found: Executions.

    Returns:
        None when none failed.
    """
    failed = [observation for observation in found if not observation.ok]
    if len(failed) == 0:
        return None
    by_pass: dict[str, list[str]] = {}
    for observation in failed:
        by_pass.setdefault(observation.pass_name, []).append(str(observation.record['outcome']))
    errors = [observation for observation in failed if observation.record['outcome'] == 'error']
    return Failure(
        kinds={name: _kind(outcomes) for name, outcomes in by_pass.items()},
        brands=tuple(sorted({observation.brand for observation in failed})),
        error=(errors or failed)[0].record.get('error'),
    )


def merge_failures(first: Failure | None, second: Failure | None) -> Failure | None:
    """Combine two failure summaries.

    Parameters:
        first: One, or None.
        second: The other, or None.

    Returns:
        Their union; in each pass, an error where either was one.
    """
    if first is None or second is None:
        return first if second is None else second
    kinds = {
        name: _kind([first.kinds.get(name, 'timeout'), second.kinds.get(name, 'timeout')])
        for name in {*first.kinds, *second.kinds}
    }
    return Failure(
        kinds=kinds,
        brands=tuple(sorted({*first.brands, *second.brands})),
        error=first.error if first.error is not None else second.error,
    )


@dataclass(frozen=True)
class Verdict:
    """How a unit's rows compare on the two brands.

    Attributes:
        rows_verdict: What the successful executions say: ``equal``,
            ``equal_unordered``, ``different``, or ``missing`` where a brand has none.
        rows_reason: The ``equal_unordered`` reason, ``limit`` or ``no_limit`` for
            ``different``, why a build is ``different``, or the brand missing.
        rows: The row counts (for a build, the rows inserted) each brand had, by brand.
        unstable: The brands whose own executions disagreed in order or rows.
        failure: The failed executions, or None.
        one_sided: The passes in which one brand executed it and the other did not.
        ran: The passes in which either brand executed it.
    """

    rows_verdict: str
    rows_reason: str
    rows: Mapping[str, tuple[int, ...]]
    unstable: tuple[str, ...] = ()
    failure: Failure | None = None
    one_sided: tuple[str, ...] = ()
    ran: tuple[str, ...] = ()

    @property
    def verdict(self) -> str:
        """The verdict: the failure's kind where an execution failed, else the rows'."""
        return self.rows_verdict if self.failure is None else self.failure.kind

    def verdict_in(self, pass_name: str) -> str:
        """Return the verdict in one pass.

        Parameters:
            pass_name: The pass.

        Returns:
            `NOT_RUN` where neither brand executed it in that pass; the kind of the
            failures in that pass where an execution failed in it; ``missing`` where one
            brand executed it in that pass and the other did not; else the rows' verdict.
        """
        if pass_name not in self.ran:
            return NOT_RUN
        if self.failure is not None and pass_name in self.failure.kinds:
            return self.failure.kinds[pass_name]
        if pass_name in self.one_sided:
            return 'missing'
        return self.rows_verdict

    @property
    def reason(self) -> str:
        """Why: the rows' reason, and where an execution failed, where and in which passes."""
        if self.failure is None:
            return self.rows_reason
        rows = ' '.join(part for part in (self.rows_verdict, self.rows_reason) if part != '')
        return (
            f'rows {rows}; failed on {",".join(self.failure.brands)} '
            f'in {",".join(self.failure.passes)}'
        )

    def comparable_in(self, pass_name: str) -> bool:
        """Whether the unit is timed for comparison in a pass.

        Parameters:
            pass_name: The pass.

        Returns:
            True when its rows are equal or equal unordered and no execution of it failed
            in the pass on either brand.
        """
        return self.verdict_in(pass_name) in COMPARABLE


def _order_reason(entry: Mapping[str, Any]) -> str:
    """Return why a statement's rows may come back in another order."""
    if not entry.get('order_by', False):
        return 'no_order_by'
    if FLAG_ORDER in entry.get('flags', []):
        return 'order_may_differ'
    return 'neither'


def rows_verdict(
    mysql: Sequence[Observation], postgresql: Sequence[Observation], entry: Mapping[str, Any]
) -> Verdict:
    """Judge a unit's rows from its executions on the two brands.

    Parameters:
        mysql: Its MySQL executions.
        postgresql: Its PostgreSQL executions under one variant.
        entry: The statement's catalog entry (its clauses and flags).

    Returns:
        The verdict on its successful executions, with its failed ones beside it.
    """
    sides = {MYSQL: mysql, POSTGRESQL: postgresql}
    good = {brand: [o for o in found if o.ok] for brand, found in sides.items()}
    rows = {
        brand: tuple(sorted({int(o.record['rows']) for o in found}))
        for brand, found in good.items()
    }
    unstable = tuple(
        brand for brand, found in good.items() if len({o.record['ordered'] for o in found}) > 1
    )
    failure = failure_of([*mysql, *postgresql])
    missing = [brand for brand, found in good.items() if len(found) == 0]
    both = good[MYSQL] + good[POSTGRESQL]
    if len(missing) > 0:
        verdict, reason = 'missing', f'no successful execution on {",".join(missing)}'
    elif len({o.record['ordered'] for o in both}) == 1:
        verdict, reason = 'equal', ''
    elif len({o.record['multiset'] for o in both}) == 1:
        verdict, reason = 'equal_unordered', _order_reason(entry)
    else:
        verdict, reason = 'different', 'limit' if entry.get('limit', False) else 'no_limit'
    return Verdict(
        verdict,
        reason,
        rows,
        unstable,
        failure,
        _one_sided(mysql, postgresql),
        _ran(mysql, postgresql),
    )


def _one_sided(mysql: Sequence[Observation], postgresql: Sequence[Observation]) -> tuple[str, ...]:
    """Return the passes in which one brand has executions of a unit and the other none."""
    ran = [{o.pass_name for o in found} for found in (mysql, postgresql)]
    return tuple(sorted(ran[0] ^ ran[1]))


def _ran(mysql: Sequence[Observation], postgresql: Sequence[Observation]) -> tuple[str, ...]:
    """Return the passes in which either brand has executions of a unit."""
    return tuple(sorted({o.pass_name for o in (*mysql, *postgresql)}))


def build_verdict(
    select: Verdict, mysql: Sequence[Observation], postgresql: Sequence[Observation]
) -> Verdict:
    """Judge a build from its ``SELECT``'s verdict and its own executions.

    Parameters:
        select: The verdict on its ``SELECT`` alone.
        mysql: Its MySQL build executions.
        postgresql: Its PostgreSQL build executions under one variant.

    Returns:
        The ``SELECT``'s rows verdict, ``different`` instead when the two brands inserted
        different numbers of rows, with the failures of both the ``SELECT`` and the build.
    """
    inserted = {
        brand: tuple(sorted({int(o.record['inserted']) for o in found if o.ok}))
        for brand, found in ((MYSQL, mysql), (POSTGRESQL, postgresql))
    }
    verdict, reason = select.rows_verdict, select.rows_reason
    if verdict in COMPARABLE and len({*inserted[MYSQL], *inserted[POSTGRESQL]}) > 1:
        verdict, reason = 'different', 'inserted rows differ'
    failure = merge_failures(select.failure, failure_of([*mysql, *postgresql]))
    one_sided = tuple(sorted({*select.one_sided, *_one_sided(mysql, postgresql)}))
    ran = tuple(sorted({*select.ran, *_ran(mysql, postgresql)}))
    return Verdict(verdict, reason, inserted, select.unstable, failure, one_sided, ran)


@dataclass
class Comparison:
    """Everything a rendering needs.

    Attributes:
        sessions: The sessions, in the order given.
        catalog: Each statement's catalog entry, by key, in capture order.
        blocks: Each block's tag and family, in capture order.
        variants: The PostgreSQL variants, the server as configured first.
        verdicts: Per variant, each unit's verdict.
        observations: Every execution of every session.
        runs: Each pass and PostgreSQL variant some PostgreSQL session ran, in pass order
            and then in the order of `variants`.
    """

    sessions: list[SessionRun]
    catalog: dict[str, Mapping[str, Any]]
    blocks: list[tuple[str, str]]
    variants: list[str]
    verdicts: dict[str, dict[tuple[str, str], Verdict]]
    observations: list[Observation]
    runs: list[tuple[str, str]]

    def brand_sessions(self, brand: str) -> list[int]:
        """Return the places of a brand's sessions."""
        return [number for number, session in enumerate(self.sessions) if session.brand == brand]

    def executed(self, brand: str, pass_name: str, variant: str) -> list[Observation]:
        """Return a brand's executions in one pass, under the variant it ran.

        Parameters:
            brand: The brand.
            pass_name: The pass.
            variant: The PostgreSQL variant; MySQL's executions are always the baseline's.

        Returns:
            The executions.
        """
        wanted = BASELINE if brand == MYSQL else variant
        return [
            o
            for o in self.observations
            if o.brand == brand and o.pass_name == pass_name and o.variant == wanted
        ]


def block_family(tag: str) -> str:
    """Return a block's scenario family.

    Parameters:
        tag: The block's tag.

    Returns:
        The tag up to its first ``.`` or ``/``.
    """
    return tag.split('/')[0].split('.')[0]


def compare_sessions(sessions: Sequence[SessionRun]) -> Comparison:
    """Judge every unit's rows under every PostgreSQL variant.

    Parameters:
        sessions: The sessions, checked by `check_sessions`.

    Returns:
        The comparison.
    """
    catalog: dict[str, Mapping[str, Any]] = {}
    blocks: dict[str, str] = {}
    for session in sessions:
        for entry in session.details.get('statements', []):
            key = f'{entry["tag"]}#{entry["position"]}'
            catalog.setdefault(key, entry)
            blocks.setdefault(str(entry['tag']), block_family(str(entry['tag'])))
    found = observations(sessions)
    variants = [
        BASELINE,
        *sorted({o.variant for o in found if o.brand == POSTGRESQL and o.variant != BASELINE}),
    ]
    ran = {(o.pass_name, o.variant) for o in found if o.brand == POSTGRESQL}
    runs = [(p, v) for p in PASSES for v in variants if (p, v) in ran]
    by_unit: dict[tuple[str, str, str], list[Observation]] = {}
    for observation in found:
        if observation.brand == MYSQL and observation.variant != BASELINE:
            continue
        side = MYSQL if observation.brand == MYSQL else f'{POSTGRESQL}:{observation.variant}'
        by_unit.setdefault((side, *observation.unit), []).append(observation)
    units = sorted({observation.unit for observation in found})
    verdicts: dict[str, dict[tuple[str, str], Verdict]] = {}
    for variant in variants:
        judged: dict[tuple[str, str], Verdict] = {}
        for key, part in units:
            if part == Part.BUILD.value:
                continue
            mine = by_unit.get((MYSQL, key, part), [])
            theirs = by_unit.get((f'{POSTGRESQL}:{variant}', key, part), [])
            judged[(key, part)] = rows_verdict(mine, theirs, catalog.get(key, {}))
        for key, part in units:
            if part != Part.BUILD.value:
                continue
            select = judged.get((key, Part.SELECT.value), Verdict('missing', 'no SELECT alone', {}))
            mine = by_unit.get((MYSQL, key, part), [])
            theirs = by_unit.get((f'{POSTGRESQL}:{variant}', key, part), [])
            judged[(key, part)] = build_verdict(select, mine, theirs)
        verdicts[variant] = judged
    return Comparison(
        sessions=list(sessions),
        catalog=catalog,
        blocks=list(blocks.items()),
        variants=variants,
        verdicts=verdicts,
        observations=found,
        runs=runs,
    )


def statement_unit(verdicts: Mapping[tuple[str, str], Verdict], key: str) -> tuple[str, str]:
    """Return the unit whose verdict is a statement's: a build's, else the statement's own.

    Parameters:
        verdicts: One variant's verdicts.
        key: The statement's key.

    Returns:
        The unit.
    """
    build = (key, Part.BUILD.value)
    return build if build in verdicts else (key, Part.STATEMENT.value)


@dataclass(frozen=True)
class VerdictCount:
    """How many statements had each verdict in one pass under one variant.

    Attributes:
        pass_name: The pass.
        variant: The PostgreSQL variant.
        verdicts: Statements per verdict (`Verdict.verdict_in`).
        unordered: The ``equal_unordered`` statements per reason.
    """

    pass_name: str
    variant: str
    verdicts: Mapping[str, int]
    unordered: Mapping[str, int]


def verdict_counts(comparison: Comparison) -> list[VerdictCount]:
    """Count the statements per verdict, per pass and variant some session ran.

    Parameters:
        comparison: The comparison.

    Returns:
        One count per pass and variant of `Comparison.runs`. A statement counts once, by
        its build's verdict where it is a build, and only in the passes in which it ran.
    """
    counts = []
    for pass_name, variant in comparison.runs:
        judged = comparison.verdicts[variant]
        keys = sorted({key for key, _ in judged})
        found = [judged[statement_unit(judged, key)] for key in keys]
        found = [verdict for verdict in found if verdict.verdict_in(pass_name) != NOT_RUN]
        verdicts = Counter(verdict.verdict_in(pass_name) for verdict in found)
        unordered = Counter(
            verdict.rows_reason
            for verdict in found
            if verdict.verdict_in(pass_name) == 'equal_unordered'
        )
        counts.append(
            VerdictCount(pass_name, variant, dict(sorted(verdicts.items())), dict(unordered))
        )
    return counts
