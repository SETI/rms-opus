"""The timings of a comparison: which units are summed, each brand's figures, and what is left out.

Only ``equal`` and ``equal_unordered`` statements, in a pass in which no execution of
them failed on either side, are timed for comparison (`comparable_units`); every other
executed statement is left out of both servers' sums, and `left_out` says what each
server did with it. A block's figure in one execution is the sum of its comparable
units' times, a build's ``SELECT`` alone left out
(`benchmarks.brand_probe._session.block_seconds`); a family's is the sum of its blocks'
in the same execution, taken only from a session that ran every block of the family that
has a comparable statement. Per session the figure is the median over its executions
(`benchmarks.compare.summarize`); per brand, the median of its sessions' figures, with
their spread (`benchmarks.results.spread`), their range and their count (`Figure`). Two
brands' figures are **apart** when the ranges of their session figures do not overlap,
which is judged only with two sessions or more on each (`apart`).
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from benchmarks.brand_probe._compare import Verdict, block_family
from benchmarks.brand_probe._script import MYSQL, POSTGRESQL, Part
from benchmarks.brand_probe._session import BASELINE, WARM, block_seconds
from benchmarks.compare import summarize
from benchmarks.results import median, spread

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from benchmarks.brand_probe._compare import Comparison, Observation

#: The run kind the synthetic per-session contents are given, so that
#: `benchmarks.compare.summarize` reads them.
SUMMARIZED_KIND = 'db'

#: The fewest sessions of each brand whose figures `apart` judges.
SESSIONS_FOR_A_VERDICT = 2


@dataclass(frozen=True)
class Figure:
    """One metric on one brand, over its sessions.

    Attributes:
        center: The median of the sessions' medians.
        spread: The range of the sessions' medians over that median, or None for a
            single session.
        sessions: How many sessions hold it.
        low: The smallest session median.
        high: The largest session median.
    """

    center: float
    spread: float | None
    sessions: int
    low: float
    high: float


def session_contents(
    comparison: Comparison,
    brand: str,
    pass_name: str,
    variant: str,
    comparable: Mapping[str, frozenset[tuple[str, str]]],
) -> list[dict[str, Any]]:
    """Return per session a result-shaped content of the comparable sums, per execution.

    Parameters:
        comparison: The comparison.
        brand: The brand.
        pass_name: The pass.
        variant: The variant the brand ran (MySQL's is always the baseline).
        comparable: Per block, the units timed for comparison.

    Returns:
        One content per session of the brand, whose runs are the executions in order and
        whose metrics are ``block.<tag>`` and ``family.<family>`` sums and
        ``unit.<key>.<part>`` times, ready for `benchmarks.compare.summarize`. An
        execution has a family's sum only when the session ran every block of the family
        that has a comparable unit, so that no session's family figure covers fewer blocks
        than another's.
    """
    family_of = dict(comparison.blocks)
    needed: dict[str, set[str]] = {}
    for tag, timed in comparable.items():
        if len(timed) > 0:
            needed.setdefault(family_of.get(tag, block_family(tag)), set()).add(tag)
    contents = []
    for number in comparison.brand_sessions(brand):
        session = comparison.sessions[number]
        record = session.details['passes'].get(pass_name, {}).get(variant)
        runs: dict[int, dict[str, float]] = {}
        families: dict[int, dict[str, tuple[float, set[str]]]] = {}
        blocks = {} if record is None else record['blocks']
        for tag, block in blocks.items():
            wanted = comparable.get(tag, frozenset())
            family = family_of.get(tag, block_family(tag))
            for execution, entry in enumerate(block['executions']):
                units = [unit for unit in entry['units'] if (unit['key'], unit['part']) in wanted]
                if len(units) == 0:
                    continue
                metrics = runs.setdefault(execution, {})
                total = block_seconds(units)
                metrics[f'block.{tag}'] = total
                seconds, tags = families.setdefault(execution, {}).get(family, (0.0, set()))
                families[execution][family] = (seconds + total, tags | {tag})
                for unit in units:
                    if unit['part'] != Part.STATEMENT.value:
                        metrics[f'unit.{unit["key"]}.{unit["part"]}'] = float(unit['seconds'])
        for execution, sums in families.items():
            for family, (seconds, tags) in sums.items():
                if tags == needed.get(family, set()):
                    runs[execution][f'family.{family}'] = seconds
        contents.append(
            {
                'runs': [
                    {'kind': SUMMARIZED_KIND, 'metrics': runs[execution], 'samples': {}}
                    for execution in sorted(runs)
                ]
            }
        )
    return contents


def figure(contents: Sequence[Mapping[str, Any]], metric: str) -> Figure | None:
    """Return a metric's figure over a brand's sessions.

    Parameters:
        contents: The brand's per-session contents (`session_contents`).
        metric: The metric.

    Returns:
        The figure, or None when no session holds the metric.
    """
    centers = []
    for content in contents:
        summaries = summarize(content)
        if metric in summaries:
            centers.append(summaries[metric].center)
    if len(centers) == 0:
        return None
    return Figure(
        center=median(centers),
        spread=spread(centers) if len(centers) > 1 else None,
        sessions=len(centers),
        low=min(centers),
        high=max(centers),
    )


def apart(mine: Figure | None, theirs: Figure | None) -> bool | None:
    """Say whether two brands' figures lie apart, beyond each one's own noise.

    Parameters:
        mine: One brand's figure.
        theirs: The other's.

    Returns:
        Whether the ranges of the two brands' session figures do not overlap; None when
        either figure is missing or rests on fewer than `SESSIONS_FOR_A_VERDICT`
        sessions, which say nothing of their own spread.
    """
    if mine is None or theirs is None:
        return None
    if min(mine.sessions, theirs.sessions) < SESSIONS_FOR_A_VERDICT:
        return None
    return mine.high < theirs.low or theirs.high < mine.low


def comparable_units(
    comparison: Comparison, pass_name: str, variants: Iterable[str]
) -> dict[str, frozenset[tuple[str, str]]]:
    """Return, per block, the units timed for comparison in a pass under every variant given.

    Parameters:
        comparison: The comparison.
        pass_name: The pass.
        variants: The variants whose verdicts must all allow the unit.

    Returns:
        Per block tag, its comparable units.
    """
    chosen = list(variants)
    result: dict[str, set[tuple[str, str]]] = {tag: set() for tag, _ in comparison.blocks}
    for unit, verdict in comparison.verdicts[chosen[0]].items():
        allowed = all(
            comparison.verdicts[variant].get(unit, verdict).comparable_in(pass_name)
            for variant in chosen
        )
        if allowed:
            tag = unit[0].rsplit('#', 1)[0]
            result.setdefault(tag, set()).add(unit)
    return {tag: frozenset(units) for tag, units in result.items()}


def executed_units(comparison: Comparison) -> dict[str, set[tuple[str, str]]]:
    """Return, per block, every unit any session executed, a build's ``SELECT`` left out.

    Parameters:
        comparison: The comparison.

    Returns:
        Per block tag, its units.
    """
    found: dict[str, set[tuple[str, str]]] = {}
    for observation in comparison.observations:
        if observation.record['part'] != Part.SELECT.value:
            found.setdefault(observation.tag, set()).add(observation.unit)
    return found


@dataclass(frozen=True)
class ServerOutcome:
    """What one server did with one unit in one pass, over every session of it.

    Attributes:
        executions: Its executions.
        timeouts: How many were stopped by the statement's limit.
        errors: How many failed otherwise.
        error_classes: The failures' classes, as the session recorded them.
        median_s: The median over sessions of each session's median time of its
            successful executions, or None when none succeeded.
        timeout_ms: The limit the statement carried, or None.
    """

    executions: int
    timeouts: int
    errors: int
    error_classes: tuple[str, ...]
    median_s: float | None
    timeout_ms: int | None


@dataclass(frozen=True)
class LeftOut:
    """An executed unit left out of a pass's sums, with what each server did with it.

    Attributes:
        unit: The statement's key and the unit's part.
        verdict: Its verdict in the pass (`benchmarks.brand_probe._compare.Verdict.verdict_in`).
        reason: The verdict's reason.
        servers: Per brand, what it did (`ServerOutcome`).
    """

    unit: tuple[str, str]
    verdict: str
    reason: str
    servers: Mapping[str, ServerOutcome]


def _outcome(found: Sequence[Observation], timeout_ms: int | None) -> ServerOutcome:
    """Summarize one server's executions of one unit."""
    by_session: dict[int, list[float]] = {}
    for observation in found:
        if observation.ok:
            by_session.setdefault(observation.session, []).append(
                float(observation.record['seconds'])
            )
    medians = [statistics.median(values) for values in by_session.values()]
    failed = [o for o in found if not o.ok]
    errors = [o for o in failed if o.record['outcome'] == 'error']
    return ServerOutcome(
        executions=len(found),
        timeouts=len(failed) - len(errors),
        errors=len(errors),
        error_classes=tuple(sorted({str(o.record['error_class']) for o in errors})),
        median_s=statistics.median(medians) if len(medians) > 0 else None,
        timeout_ms=timeout_ms,
    )


def left_out(comparison: Comparison, pass_name: str, variant: str) -> list[LeftOut]:
    """List every executed unit a pass's sums leave out under one variant.

    Parameters:
        comparison: The comparison.
        pass_name: The pass.
        variant: The PostgreSQL variant.

    Returns:
        In key order, each unit some session executed in the pass (a build's ``SELECT``
        alone left out, as from the sums) that is not compared under the variant, with
        its verdict and reason and what each server did with it.
    """
    judged = comparison.verdicts[variant]
    executed = {
        brand: comparison.executed(brand, pass_name, variant) for brand in (MYSQL, POSTGRESQL)
    }
    units = sorted(
        {
            o.unit
            for found in executed.values()
            for o in found
            if o.record['part'] != Part.SELECT.value
        }
    )
    entries = []
    for unit in units:
        verdict = judged.get(unit, Verdict('missing', 'not judged', {}))
        if verdict.comparable_in(pass_name):
            continue
        timeout_ms = comparison.catalog.get(unit[0], {}).get('timeout_ms')
        servers = {
            brand: _outcome([o for o in found if o.unit == unit], timeout_ms)
            for brand, found in executed.items()
        }
        entries.append(LeftOut(unit, verdict.verdict_in(pass_name), verdict.reason, servers))
    return entries


def fetch_share(
    comparison: Comparison,
    brand: str,
    tags: Iterable[str],
    comparable: Mapping[str, frozenset[tuple[str, str]]],
) -> float | None:
    """Return the share of a brand's warm time spent fetching rows, over some blocks.

    Parameters:
        comparison: The comparison.
        brand: The brand.
        tags: The blocks.
        comparable: Per block, the units timed for comparison in the warm pass.

    Returns:
        The fetch time of the comparable units over their time in all, over every warm
        execution of every session of the brand as configured, a build's ``SELECT``
        alone left out as from the sums; None when they took no time.
    """
    wanted = set(tags)
    fetched = total = 0.0
    for observation in comparison.executed(brand, WARM, BASELINE):
        if observation.tag not in wanted or observation.record['part'] == Part.SELECT.value:
            continue
        if observation.unit in comparable.get(observation.tag, frozenset()):
            fetched += float(observation.record['fetch_s'])
            total += float(observation.record['seconds'])
    return None if total == 0 else fetched / total
