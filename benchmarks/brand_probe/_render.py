"""Render a comparison of the two brands as Markdown, and write where rows differ."""

from __future__ import annotations

import os
import statistics
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchmarks.bench_server import GIB
from benchmarks.brand_probe._compare import NOT_RUN, VERIFIED_LOADS, dump_identity, verdict_counts
from benchmarks.brand_probe._script import MYSQL, POSTGRESQL, Part
from benchmarks.brand_probe._session import (
    BASELINE,
    PASSES,
    WARM,
    WARM_CONNECTION,
    kept_rows_name,
)
from benchmarks.brand_probe._timings import (
    apart,
    comparable_units,
    executed_units,
    fetch_share,
    figure,
    left_out,
    session_contents,
)
from benchmarks.compare import format_number, format_percent
from benchmarks.results import REPO_ROOT, portable

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from benchmarks.brand_probe._compare import Comparison, SessionRun, Verdict
    from benchmarks.brand_probe._timings import Figure, ServerOutcome

#: How many differing rows a difference file shows of each kind.
DIFFERENCE_ROWS = 10

#: Milliseconds per second: the tables show times in milliseconds.
_MS = 1000.0

#: Each brand's name in prose.
_SERVER_NAMES = {MYSQL: 'MySQL', POSTGRESQL: 'PostgreSQL'}

#: What the tables call the PostgreSQL server as its configuration file sets it.
AS_CONFIGURED = 'as configured'


def resolve_scratch(value: str) -> Path:
    """Turn a session's recorded scratch directory back into a path.

    Parameters:
        value: The directory as `benchmarks.results.portable` wrote it.

    Returns:
        The path: ``~`` expanded, and a relative path taken from the checkout's root.
    """
    path = Path(os.path.expanduser(value))
    return path if path.is_absolute() else REPO_ROOT / path


def run_name(variant: str) -> str:
    """Name a PostgreSQL run in a table, so that a variant is never taken for the baseline.

    Parameters:
        variant: `BASELINE` or a variant's name.

    Returns:
        `AS_CONFIGURED` for the baseline, ``variant <name>`` for a variant.
    """
    return AS_CONFIGURED if variant == BASELINE else f'variant {variant}'


def _ms(value: float | None) -> str:
    """Format seconds as milliseconds, or a dash."""
    return format_number(None if value is None else value * _MS)


def _ratio(mysql: Figure | None, postgresql: Figure | None) -> str:
    """Format PostgreSQL's figure over MySQL's, or a dash."""
    if mysql is None or postgresql is None or mysql.center == 0:
        return '-'
    return f'{postgresql.center / mysql.center:.3g}'


def _apart(mysql: Figure | None, postgresql: Figure | None) -> str:
    """Say whether the two servers' ranges of session figures lie apart."""
    if mysql is None or postgresql is None:
        return '-'
    verdict = apart(mysql, postgresql)
    if verdict is None:
        return 'too few sessions'
    return 'yes' if verdict else 'no'


def _spread(value: Figure | None) -> str:
    """Format a figure's spread over sessions, or a dash for one session."""
    return '-' if value is None or value.spread is None else format_percent(value.spread)


def _count(value: Figure | None) -> str:
    """Format the number of sessions behind a figure."""
    return '0' if value is None else str(value.sessions)


def _share(value: float | None) -> str:
    """Format a share as a percentage, or a dash."""
    return '-' if value is None else f'{value * 100:.0f}%'


class _Figures:
    """Each brand's per-session contents for one pass."""

    def __init__(
        self,
        comparison: Comparison,
        pass_name: str,
        comparable: Mapping[str, frozenset[tuple[str, str]]],
    ) -> None:
        """Gather the contents of every session of both brands, and the variants'.

        Parameters:
            comparison: The comparison.
            pass_name: The pass.
            comparable: Per block, the units timed for comparison.
        """
        self.mysql = session_contents(comparison, MYSQL, pass_name, BASELINE, comparable)
        self.postgresql = {
            variant: session_contents(comparison, POSTGRESQL, pass_name, variant, comparable)
            for variant in comparison.variants
        }

    def cells(self, metric: str, variants: Sequence[str], allowed: Sequence[bool]) -> list[str]:
        """Return a row's figure cells for one metric.

        Parameters:
            metric: The metric.
            variants: The PostgreSQL variants beyond the baseline shown in the table.
            allowed: Per variant, whether the metric is compared under it.

        Returns:
            MySQL's median, sessions and spread; PostgreSQL's as configured; their ratio;
            whether their ranges lie apart; then each variant's median, sessions and
            ratio.
        """
        mine = figure(self.mysql, metric)
        theirs = figure(self.postgresql[BASELINE], metric)
        cells = [
            _ms(None if mine is None else mine.center),
            _count(mine),
            _spread(mine),
            _ms(None if theirs is None else theirs.center),
            _count(theirs),
            _spread(theirs),
            _ratio(mine, theirs),
            _apart(mine, theirs),
        ]
        for variant, ok in zip(variants, allowed, strict=True):
            other = figure(self.postgresql[variant], metric) if ok else None
            cells += [_ms(None if other is None else other.center), _count(other)]
            cells.append(_ratio(mine, other))
        return cells


def _header(first: str, variants: Sequence[str], extra: Sequence[str] = ()) -> list[str]:
    """Return a timing table's header and rule lines."""
    configured = f'PostgreSQL {AS_CONFIGURED}'
    columns = [
        first,
        *extra,
        'MySQL (ms)',
        'MySQL sessions',
        'MySQL spread',
        f'{configured} (ms)',
        f'{configured} sessions',
        f'{configured} spread',
        f'{configured} / MySQL',
        'Apart',
    ]
    for variant in variants:
        name = f'PostgreSQL {run_name(variant)}'
        columns += [f'{name} (ms)', f'{name} sessions', f'{name} / MySQL']
    return ['| ' + ' | '.join(columns) + ' |', '|' + '---|' * len(columns)]


def _row(cells: Sequence[str]) -> str:
    """Return one table row."""
    return '| ' + ' | '.join(cells) + ' |'


def _compared(compared: int, had: int) -> str:
    """Say how many statements a sum counts of those executed."""
    return f'{compared} of {had} ({had - compared} left out)'


def _pass_tables(comparison: Comparison, pass_name: str) -> list[str]:
    """Render one pass's block, build and family tables, and what they leave out."""
    variants = [
        v for v in comparison.variants if v != BASELINE and (pass_name, v) in comparison.runs
    ]
    base = comparable_units(comparison, pass_name, [BASELINE])
    with_variant = {
        variant: comparable_units(comparison, pass_name, [BASELINE, variant])
        for variant in variants
    }
    figures = _Figures(comparison, pass_name, base)
    executed = executed_units(comparison)
    counts: dict[str, tuple[int, int]] = {}
    lines = [f'## Blocks, {pass_name} pass', '']
    lines += _header('Block', variants, ['Statements compared'])
    for tag, _ in comparison.blocks:
        had = len(executed.get(tag, set()))
        compared = len([u for u in base.get(tag, frozenset()) if u[1] != Part.SELECT.value])
        counts[tag] = (compared, had)
        allowed = [with_variant[v].get(tag) == base.get(tag) for v in variants]
        cells = figures.cells(f'block.{tag}', variants, allowed)
        lines.append(_row([f'`{tag}`', _compared(compared, had), *cells]))
    builds = sorted(
        {unit for units in base.values() for unit in units if unit[1] != Part.STATEMENT.value}
    )
    lines += ['', f'## Search builds, {pass_name} pass', '']
    if len(builds) == 0:
        lines.append('No build is compared in this pass.')
    else:
        lines += _header('Build', variants, ['Part'])
        for key, part in builds:
            tag = key.rsplit('#', 1)[0]
            allowed = [(key, part) in with_variant[v].get(tag, frozenset()) for v in variants]
            cells = figures.cells(f'unit.{key}.{part}', variants, allowed)
            lines.append(_row([f'`{key}`', part, *cells]))
    families: dict[str, list[str]] = {}
    for tag, family in comparison.blocks:
        families.setdefault(family, []).append(tag)
    lines += ['', f'## Totals by scenario family, {pass_name} pass', '']
    lines += _header('Family', variants, ['Blocks', 'Statements compared'])
    for family, tags in families.items():
        allowed = [all(with_variant[v].get(t) == base.get(t) for t in tags) for v in variants]
        cells = figures.cells(f'family.{family}', variants, allowed)
        compared = sum(counts[tag][0] for tag in tags)
        had = sum(counts[tag][1] for tag in tags)
        lines.append(_row([family, str(len(tags)), _compared(compared, had), *cells]))
    if len(variants) > 0:
        lines += [
            '',
            'A variant column shows a dash where the variant leaves out a statement the '
            'server as configured compares, since the two would then time different '
            'statements.',
        ]
    if pass_name == WARM:
        lines += ['', *_fetch_lines(comparison, families, base)]
    lines += ['', *_left_out_lines(comparison, pass_name)]
    return lines


def _fetch_lines(
    comparison: Comparison,
    families: Mapping[str, Sequence[str]],
    comparable: Mapping[str, frozenset[tuple[str, str]]],
) -> list[str]:
    """Render the share of each family's warm time each server spent fetching rows."""
    lines = [
        '## Share of the warm time spent fetching rows',
        '',
        'Of the time of the statements compared in the warm pass, the share between the '
        'end of the execution and the last row fetched, over every execution, as each '
        'driver receives and decodes the rows its own way; PostgreSQL as configured.',
        '',
        '| Family | MySQL | PostgreSQL |',
        '|---|---|---|',
    ]
    for family, tags in families.items():
        shares = [fetch_share(comparison, brand, tags, comparable) for brand in _SERVER_NAMES]
        lines.append(_row([family, *(_share(share) for share in shares)]))
    return lines


def _server_cell(outcome: ServerOutcome) -> str:
    """Say what one server did with a statement left out."""
    if outcome.executions == 0:
        return 'not run'
    parts = []
    if outcome.timeouts > 0:
        limit = '' if outcome.timeout_ms is None else f' at {outcome.timeout_ms} ms'
        parts.append(f'timeout{limit} ({outcome.timeouts} of {outcome.executions})')
    if outcome.errors > 0:
        classes = ', '.join(outcome.error_classes)
        parts.append(f'error {classes} ({outcome.errors} of {outcome.executions})')
    if outcome.median_s is not None:
        parts.append(f'{_ms(outcome.median_s)} ms')
    return '; '.join(parts)


def _left_out_lines(comparison: Comparison, pass_name: str) -> list[str]:
    """Render every executed statement the pass's sums leave out, and why."""
    lines = [f'## Statements left out of the sums, {pass_name} pass', '']
    rows = []
    for run_pass, variant in comparison.runs:
        if run_pass != pass_name:
            continue
        for entry in left_out(comparison, pass_name, variant):
            rows.append(
                _row(
                    [
                        f'`{entry.unit[0]}`',
                        entry.unit[1],
                        run_name(variant),
                        entry.verdict,
                        entry.reason or '-',
                        _server_cell(entry.servers[MYSQL]),
                        _server_cell(entry.servers[POSTGRESQL]),
                    ]
                )
            )
    if len(rows) == 0:
        return [*lines, "None: every executed statement is in both servers' sums."]
    lines += [
        "Each server's cell gives the timeouts, with the limit the statement carried, the "
        'errors by class, and the median time of the executions that succeeded.',
        '',
        '| Statement | Part | PostgreSQL | Verdict | Reason | MySQL | PostgreSQL |',
        '|---|---|---|---|---|---|---|',
        *rows,
    ]
    return lines


def _largest(session: SessionRun, figure_name: str) -> int | None:
    """Return the largest value of a figure a session's cold starts reported."""
    values = [
        int(block['cold_start'][figure_name])
        for variants in session.details['passes'].values()
        for record in variants.values()
        for block in record['blocks'].values()
        if 'cold_start' in block
    ]
    return max(values) if len(values) > 0 else None


def _cold_cell(session: SessionRun) -> str:
    """Say a session's least cold start, against its limit."""
    limit = session.details['cold_start_limit']
    worst = _largest(session, str(limit['figure']))
    if worst is None:
        return '-'
    return f'{worst} {limit["figure"]} (limit {limit["limit"]})'


def _gib(value: Any) -> str:
    """Format bytes as GiB, or a dash."""
    return '-' if value is None else f'{int(value) / GIB:.2f}'


def _peak(session: SessionRun) -> int | None:
    """Return the largest memory peak a session's passes read in the server's scope."""
    peaks = [
        int(record['memory_scope']['peak_bytes'])
        for variants in session.details['passes'].values()
        for record in variants.values()
        if 'memory_scope' in record
    ]
    return max(peaks) if len(peaks) > 0 else None


def _session_lines(sessions: Sequence[SessionRun]) -> list[str]:
    """Render the sessions table."""
    lines = [
        '| Session | Brand | Started | Load average (1 min) | Passes | Other server running '
        '| MySQL copy | Memory limit (GiB) | Largest peak (GiB) | Least cold start |',
        '|---|---|---|---|---|---|---|---|---|---|',
    ]
    for session in sessions:
        passes = ', '.join(
            f'{name} ({", ".join(run_name(v) for v in variants)})'
            for name, variants in session.details['passes'].items()
        )
        other = any(
            record.get('other_server_running', False)
            for variants in session.details['passes'].values()
            for record in variants.values()
        )
        details = session.details
        copy = '-'
        if session.brand == MYSQL:
            copy = f'{details.get("mysql_copy")} (`{details.get("schema")}`)'
        lines.append(
            _row(
                [
                    f'`{session.name}`',
                    session.brand,
                    session.started_at,
                    f'{session.load_average_1m:.2f}',
                    passes,
                    'yes' if other else 'no',
                    copy,
                    _gib(details['memory_scope']['memory_max_bytes']),
                    _gib(_peak(session)),
                    _cold_cell(session),
                ]
            )
        )
    return lines


def _variant_lines(comparison: Comparison) -> list[str]:
    """Render the PostgreSQL planner variants the sessions ran, and what they are."""
    settings: dict[str, Mapping[str, str]] = {}
    for session in comparison.sessions:
        if session.brand == POSTGRESQL:
            for name, values in session.details.get('variants', {}).items():
                settings.setdefault(name, values)
    lines = ['## PostgreSQL as configured, and its planner variants', '']
    lines.append(
        f'Every PostgreSQL column headed "{AS_CONFIGURED}" is the server as its configuration '
        'file sets it: the baseline set against MySQL. A column headed "variant" is the same '
        'server with the settings below set for the session on top of that configuration; '
        'it is a second reading beside the baseline, never the baseline itself.'
    )
    ran = [variant for variant in comparison.variants if variant != BASELINE]
    if len(ran) == 0:
        return [*lines, '', 'No session ran a variant.']
    lines += ['', '| Run | Settings | Passes |', '|---|---|---|']
    for variant in ran:
        values = ', '.join(f'`{k} = {v}`' for k, v in settings.get(variant, {}).items())
        passes = ', '.join(p for p, v in comparison.runs if v == variant)
        lines.append(_row([run_name(variant), values or '-', passes]))
    return lines


def _verdict_count_lines(comparison: Comparison) -> list[str]:
    """Render the statements per verdict, per pass and PostgreSQL run."""
    counts = verdict_counts(comparison)
    names = sorted({name for count in counts for name in count.verdicts})
    reasons = sorted({name for count in counts for name in count.unordered})
    lines = [
        '## Statements by verdict',
        '',
        'Each executed statement once, a build by its own verdict; a statement that failed in '
        'a pass counts as its failure there.',
        '',
        '| Pass | PostgreSQL | '
        + ' | '.join([*names, *(f'equal_unordered: {r}' for r in reasons)])
        + ' |',
        '|' + '---|' * (2 + len(names) + len(reasons)),
    ]
    for count in counts:
        cells = [str(count.verdicts.get(name, 0)) for name in names]
        cells += [str(count.unordered.get(reason, 0)) for reason in reasons]
        lines.append(_row([count.pass_name, run_name(count.variant), *cells]))
    return lines


def _kept(session: SessionRun, key: str, part: str, variant: str) -> list[str] | None:
    """Read a session's kept rows of one unit, or None when it kept none."""
    path = resolve_scratch(str(session.details['scratch_dir'])) / 'rows'
    path /= kept_rows_name(key, part, variant)
    if not path.exists():
        return None
    return path.read_text(encoding='utf-8').splitlines()


def _first_kept(
    comparison: Comparison, brand: str, key: str, part: str, variant: str
) -> tuple[SessionRun, list[str]] | None:
    """Return the first session of a brand that kept rows of a unit, with the rows."""
    for session in comparison.sessions:
        if session.brand != brand:
            continue
        rows = _kept(session, key, part, variant)
        if rows is not None:
            return session, rows
    return None


def write_difference(
    comparison: Comparison,
    unit: tuple[str, str],
    variant: str,
    verdict: Verdict,
    directory: Path,
) -> Path | None:
    """Write the first rows in which the two brands differ for one unit.

    Parameters:
        comparison: The comparison.
        unit: The statement's key and the unit's part.
        variant: The PostgreSQL variant.
        verdict: The unit's verdict.
        directory: Where to write.

    Returns:
        The file written, or None when either brand kept no rows of the unit.
    """
    key, part = unit
    mine = _first_kept(comparison, MYSQL, key, part, BASELINE)
    theirs = _first_kept(comparison, POSTGRESQL, key, part, variant)
    if mine is None or theirs is None:
        return None
    left, right = mine[1], theirs[1]
    lines = [
        f'{key} {part}, PostgreSQL {run_name(variant)}: {verdict.verdict} '
        f'{verdict.reason}'.rstrip(),
        f'MySQL rows {",".join(map(str, verdict.rows.get(MYSQL, ())))}, '
        f'{len(left)} kept, from {mine[0].name}',
        f'PostgreSQL rows {",".join(map(str, verdict.rows.get(POSTGRESQL, ())))}, '
        f'{len(right)} kept, from {theirs[0].name}',
        '',
        'Positions at which the kept rows differ, in the order returned:',
    ]
    shown = 0
    for position in range(max(len(left), len(right))):
        if shown == DIFFERENCE_ROWS:
            break
        a = left[position] if position < len(left) else '(none)'
        b = right[position] if position < len(right) else '(none)'
        if a != b:
            lines += [f'  row {position}', f'    mysql:      {a}', f'    postgresql: {b}']
            shown += 1
    only_left = sorted(set(left) - set(right))[:DIFFERENCE_ROWS]
    only_right = sorted(set(right) - set(left))[:DIFFERENCE_ROWS]
    lines += ['', "Kept MySQL rows not among PostgreSQL's kept rows:"]
    lines += [f'  {row}' for row in only_left] or ['  (none)']
    lines += ['', "Kept PostgreSQL rows not among MySQL's kept rows:"]
    lines += [f'  {row}' for row in only_right] or ['  (none)']
    lines += [
        '',
        'Only the first rows of each side are kept, so a row missing from the other side '
        "here may lie beyond the other side's kept rows.",
    ]
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'{kept_rows_name(key, part, variant).removesuffix(".jsonl")}.txt'
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return path


def _verdict_lines(comparison: Comparison, differences: Path) -> list[str]:
    """Render the units whose rows are not equal, per pass, writing their difference files."""
    lines = [
        '| Pass | Statement | Part | PostgreSQL | Verdict | Reason | Rows (MySQL / PostgreSQL) '
        '| Unstable on | Differences |',
        '|---|---|---|---|---|---|---|---|---|',
    ]
    written: dict[tuple[tuple[str, str], str], Path | None] = {}
    listed = 0
    for pass_name, variant in comparison.runs:
        for unit, verdict in sorted(comparison.verdicts[variant].items()):
            shown = verdict.verdict_in(pass_name)
            if shown in ('equal', NOT_RUN):
                continue
            listed += 1
            if (unit, variant) not in written:
                path = None
                if verdict.rows_verdict == 'different' or verdict.rows_reason == 'neither':
                    path = write_difference(comparison, unit, variant, verdict, differences)
                written[(unit, variant)] = path
            path = written[(unit, variant)]
            rows = ' / '.join(
                ','.join(map(str, verdict.rows.get(brand, ()))) or '-'
                for brand in (MYSQL, POSTGRESQL)
            )
            lines.append(
                _row(
                    [
                        pass_name,
                        f'`{unit[0]}`',
                        unit[1],
                        run_name(variant),
                        shown,
                        verdict.reason or '-',
                        rows,
                        ', '.join(verdict.unstable) or '-',
                        '-' if path is None else f'`{portable(str(path))}`',
                    ]
                )
            )
    if listed == 0:
        return ['Every compared statement returned equal rows in equal order.']
    return lines


def _catalog_lines(comparison: Comparison) -> list[str]:
    """Render the refused statements and the counts of what was not replayed."""
    entries = list(comparison.catalog.values())
    refused = [entry for entry in entries if entry['kind'] == 'refused']
    lines = ['## Statements refused', '']
    if len(refused) == 0:
        lines.append('None.')
    else:
        lines += ['| Statement | Reason | Detail |', '|---|---|---|']
        lines += [
            _row([f'`{e["tag"]}#{e["position"]}`', str(e['reason']), str(e['detail'] or '-')])
            for e in refused
        ]
    kinds: dict[str, int] = {}
    reasons: dict[str, int] = {}
    for entry in entries:
        kinds[entry['kind']] = kinds.get(entry['kind'], 0) + 1
        if entry['kind'] == 'not_replayed':
            reasons[str(entry['reason'])] = reasons.get(str(entry['reason']), 0) + 1
    lines += ['', '## Statements by what the probe did with them', '']
    lines += ['| Kind | Statements |', '|---|---|']
    lines += [_row([kind, str(count)]) for kind, count in sorted(kinds.items())]
    lines += ['', 'Not replayed, by reason:', '', '| Reason | Statements |', '|---|---|']
    lines += [_row([reason, str(count)]) for reason, count in sorted(reasons.items())]
    return lines


def _median_of_sessions(values: Sequence[Sequence[float]]) -> float | None:
    """Return the median over sessions of each session's median, or None for none."""
    medians = [statistics.median(each) for each in values if len(each) > 0]
    return statistics.median(medians) if len(medians) > 0 else None


def _connection_lines(comparison: Comparison) -> list[str]:
    """Render what a connection costs on each server, apart from every block's figure."""
    lines = ['## Connection cost', '']
    costs = {
        brand: [
            comparison.sessions[number].details['connection_cost']
            for number in comparison.brand_sessions(brand)
            if 'connection_cost' in comparison.sessions[number].details
        ]
        for brand in (MYSQL, POSTGRESQL)
    }
    if any(len(found) == 0 for found in costs.values()):
        return [*lines, 'Not measured on both servers.', '', *_reconnection_lines(comparison)]
    blocks = {str(cost['block']) for found in costs.values() for cost in found}
    statements = {str(cost['statement']) for found in costs.values() for cost in found}
    if len(blocks) > 1 or len(statements) > 1:
        return [
            *lines,
            'Not compared: the sessions measured it on different blocks or statements ('
            + ', '.join(f'`{name}`' for name in sorted(blocks | statements))
            + ').',
            '',
            *_reconnection_lines(comparison),
        ]
    lines += [
        'Medians in milliseconds, per session over its samples, then over the sessions. A '
        'fresh connection is opened, set up, sent the statement shown and closed. The block '
        'is executed first on a fresh connection, set up untimed, then again on the same '
        'one; every statement of it counts, whatever its verdict. None of this is in any '
        'block total above.',
        '',
        f'| Server | Sessions | Fresh connection | Connect | Set-up | '
        f'{" / ".join(f"`{s}`" for s in sorted(statements))} | Close | Block | '
        'Fresh connection, first execution | Same connection, next execution | Difference |',
        '|---|---|---|---|---|---|---|---|---|---|---|',
    ]
    for brand, found in costs.items():
        steps = [
            _median_of_sessions(
                [[float(sample[step]) for sample in cost['connections']] for cost in found]
            )
            for step in ('seconds', 'connect_s', 'setup_s', 'statement_s', 'close_s')
        ]
        fresh = _median_of_sessions([[float(s) for s in cost['block_fresh_s']] for cost in found])
        kept = _median_of_sessions([[float(s) for s in cost['block_kept_s']] for cost in found])
        difference = None if fresh is None or kept is None else fresh - kept
        lines.append(
            _row(
                [
                    _SERVER_NAMES[brand],
                    str(len(found)),
                    *(_ms(step) for step in steps),
                    ', '.join(f'`{tag}`' for tag in sorted(blocks)),
                    _ms(fresh),
                    _ms(kept),
                    _ms(difference),
                ]
            )
        )
    failures = sum(int(cost['block_failures']) for found in costs.values() for cost in found)
    if failures > 0:
        lines += ['', f'Units of the block that failed during these executions: {failures}.']
    lines += ['', *_reconnection_lines(comparison)]
    return lines


def _reconnection_lines(comparison: Comparison) -> list[str]:
    """Say what the passes' connections did beside running the blocks."""
    reconnected: list[str] = []
    rolled_back: list[str] = []
    for session in comparison.sessions:
        for pass_name, variants in session.details['passes'].items():
            for variant, record in variants.items():
                connections = record.get('connections', {})
                where = f'{session.name} {pass_name} {variant}'
                reconnected += [
                    f'{where}: `{entry["key"]}` {entry["part"]}: {entry["error"]}'
                    for entry in connections.get('reconnected', [])
                ]
                rolled_back += [
                    f'{where}: `{tag}`' for tag in connections.get('transactions_rolled_back', [])
                ]
    lines = [
        f'Connections reopened because a failure broke one: {len(reconnected) or "none"}.',
        *(f'- {entry}' for entry in reconnected),
        f'Transactions found open after a block and rolled back: {len(rolled_back) or "none"}.',
        *(f'- {entry}' for entry in rolled_back),
    ]
    return lines


def _noise_lines(comparison: Comparison) -> list[str]:
    """Say what the session counts allow the tables to show of each server's noise."""
    counts = {brand: len(comparison.brand_sessions(brand)) for brand in (MYSQL, POSTGRESQL)}
    single = [_SERVER_NAMES[brand] for brand in (MYSQL, POSTGRESQL) if counts[brand] < 2]
    lines = []
    if len(single) > 0:
        lines += [
            f'There is one {" and one ".join(single)} session, so '
            f'{"their" if len(single) > 1 else "its"} figures have no spread, and the column '
            '"Apart" says "too few sessions" rather than whether the two servers differ by more '
            'than either differs from itself.'
        ]
    return lines


def render(comparison: Comparison, differences: Path) -> str:
    """Render the comparison.

    Parameters:
        comparison: The comparison.
        differences: Where to write the rows in which a statement's two brands differ.

    Returns:
        The Markdown: whether the sessions record no verified load; the sessions; the
        PostgreSQL variants; whether there is a spread;
        per pass the blocks, the search builds, the totals by scenario family, in the
        warm pass the share of time spent fetching, and the statements left out of the
        sums; the connection cost; the statements per verdict; the units whose rows are
        not equal; the refused statements; and the counts of statements by what the
        probe did with them.
    """
    first = comparison.sessions[0].details
    mysql_copy = next(
        (s.details.get('mysql_copy') for s in comparison.sessions if s.brand == MYSQL), None
    )
    postgresql = next(
        (s.details for s in comparison.sessions if s.brand != MYSQL), comparison.sessions[0].details
    )
    lines = [
        '# MySQL and PostgreSQL, statement by statement',
        '',
        f'Capture `{first.get("capture")}` (SHA-256 `{first.get("capture_sha256")}`), text '
        f'profile `{first.get("profile")}` (SHA-256 `{first.get("profile_sha256")}`). '
        f'PostgreSQL database `{postgresql.get("database")}`, its text columns collated '
        f"`{postgresql.get('text_collation')}`; MySQL timed on the copy's {mysql_copy} schema.",
        '',
    ]
    if dump_identity(comparison.sessions[0]) is None:
        lines += [
            f'No session records the verified loads it timed (`{VERIFIED_LOADS}`), so '
            'nothing shows that the sessions timed copies of one dump.',
            '',
        ]
    lines += [
        *_session_lines(comparison.sessions),
        '',
        *_variant_lines(comparison),
        '',
        *_noise_lines(comparison),
        '',
        'Times are medians in milliseconds: per session over its executions, then over the '
        'sessions, with the number of sessions behind each. A block counts only its '
        'statements whose rows are equal on both servers and that did not fail in the pass '
        'on either; a build counts its insert, not its SELECT alone. A family adds up its '
        'blocks, and only from sessions that ran each of them. "Apart" is "yes" when the '
        "range of one server's session figures does not overlap the other's.",
        '',
    ]
    if first.get('warm_connection') == WARM_CONNECTION:
        lines += [
            'A warm pass keeps one connection across its blocks, as the application keeps '
            "a worker's; a cold execution has a new one, as its restart forces.",
            '',
        ]
    passes = [p for p in PASSES if any(p in s.details['passes'] for s in comparison.sessions)]
    for pass_name in passes:
        lines += [*_pass_tables(comparison, pass_name), '']
    lines += [*_connection_lines(comparison), '']
    lines += [*_verdict_count_lines(comparison), '']
    lines += ['## Statements not equal', '', *_verdict_lines(comparison, differences), '']
    lines += [*_catalog_lines(comparison), '']
    return '\n'.join(lines)
