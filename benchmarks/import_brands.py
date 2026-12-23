"""Set import sessions of two database servers side by side: one import, two servers.

``python -m benchmarks.compare --brands RESULT.json RESULT.json [RESULT.json ...]`` sets
sessions of two servers side by side by the kind of runs every file holds
(`render_brands`): their web runs, as `benchmarks.web_brands` renders them, when every
file holds web runs; their import runs, as this module renders them, when every file
holds import runs; both when every file holds both.

An import comparison takes the result files of one or more ``bench_import`` sessions of
each of two servers -- MySQL timed with ``--memory-scope``, PostgreSQL with ``--brand
postgresql`` -- and prints Markdown: a table of the sessions, a table of the headline
metrics (`HEADLINE_METRICS`: the run's wall time, its bundle imports and finalization,
the import's peak memory, the server scope's peak and the schema's bytes on disk after
the import), a table of every phase and step both servers' imports timed, and a count of
the import metrics one server alone recorded. Each figure, spread, ratio and verdict is
as `benchmarks.web_brands` gives a web metric's: a server's figure is the median of its
sessions' medians, its spread their range over it (or one session's own spread), and the
two are **apart** when the ranges of the two servers' session figures do not overlap.
Nothing is judged.

The files are refused (`benchmarks.web_brands.check_brands`) unless they are of one
change, side and scale, each holds import runs, they are sessions of exactly two servers,
each records that its imports were held to its server's scope and the scope's memory limit
(`MEASUREMENT_KEY`), and they share every entry of `SHARED_KEYS`: one commit, one
scenario and holdings, one set of ``[import]`` keys and skipped steps, one way of
importing, and one memory budget and limit. The sessions of one server must also share
the settings `benchmarks.results.PINNED_SERVER_SETTINGS` names, MySQL's buffer pool size.

Only the full imports (`IMPORT_KIND`) are summarized: a session's unfinalized and
finalize-only runs record metrics of the same names over other work.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from benchmarks import web_brands
from benchmarks.results import ResultError
from benchmarks.web_brands import (
    apart,
    brand_figure,
    check_brands,
    format_figure,
    ordered_servers,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

#: The run kind whose metrics are set side by side.
IMPORT_KIND = 'import'

#: The environment entry every file must record: the memory limit of the scope its
#: imports' server was held to, as every import command records it, None for none.
MEASUREMENT_KEY = 'import_measurement'
REQUIRED_KEYS = (MEASUREMENT_KEY,)

#: The entry of `MEASUREMENT_KEY` naming the scope's memory limit.
SCOPE_LIMIT = 'server_scope_memory_max_bytes'

#: The environment entries every file of a comparison must share.
SHARED_KEYS = (
    'git_sha',
    'git_dirty',
    'import_scenario_hash',
    'import_holdings',
    'import_keys',
    'skipped_steps',
    'importers',
    'coordinator_importers',
    'server_memory_budget_bytes',
    *REQUIRED_KEYS,
)

#: The command line that holds a MySQL session's imports to the server's scope.
SCOPED_BY = 'bench_import --memory-scope'

#: The metrics of the headline table, in its order.
HEADLINE_METRICS = (
    'import.wall_s',
    'import.bundle_imports.wall_s',
    'import.finalization.wall_s',
    'import.obs_general_rows_per_s',
    'import.largest_alone.wall_s',
    'import.incremental.wall_s',
    'import.incremental.clone_s',
    'import.peak_tree_pss_kb',
    'import.peak_rss_kb',
    'import.largest_alone.peak_tree_pss_kb',
    'import.server.scope_peak_bytes',
    'import.server.schema_bytes',
)

#: The figure a PostgreSQL cold start records its pages left cached under, as
#: ``benchmarks.web_postgresql.COLD_FIGURE`` names it.
COLD_FIGURE = 'cached_pages_after_eviction'

#: The prefix of a metric timing one phase or step of the import's own timings.
PHASE_PREFIX = 'import.phase.'

#: The prefix of a metric timing one invocation.
INVOCATION_PREFIX = 'import.invocation.'


def _loads(content: Mapping[str, Any], key: str | None) -> str:
    """Return the range of a file's import runs' load averages, at their start or end."""
    found = [
        float(run['load_average_1m'] if key is None else run['details'][key])
        for run in content['runs']
        if run['kind'] == IMPORT_KIND and (key is None or key in run['details'])
    ]
    return '-' if len(found) == 0 else f'{min(found):.2f} to {max(found):.2f}'


def _most_cached(content: Mapping[str, Any]) -> float | None:
    """Return the most pages a cold start of a file's import runs left cached, or None."""
    found = [
        float(figures[COLD_FIGURE])
        for run in content['runs']
        if run['kind'] == IMPORT_KIND
        for figures in run['details'].get('cold_starts', {}).values()
    ]
    return max(found) if len(found) > 0 else None


def _session_rows(
    results: Sequence[tuple[Path, Mapping[str, Any]]], servers: Sequence[str]
) -> list[str]:
    """Return the sessions table: each file's server, runs, loads, limit and cold starts."""
    lines = [
        '| File | Server | Import runs | Load average at start | Load average at end | '
        'memory.max | Most pages cached after a cold start |',
        '|---|---|---|---|---|---|---|',
    ]
    for (path, content), server in zip(results, servers, strict=True):
        runs = [run for run in content['runs'] if run['kind'] == IMPORT_KIND]
        lines.append(
            f'| {path.name} | {server} | {len(runs)} | {_loads(content, None)} | '
            f'{_loads(content, "load_average_1m_at_end")} | '
            f'{content["environment"][MEASUREMENT_KEY][SCOPE_LIMIT]} | '
            f'{format_figure(_most_cached(content))} |'
        )
    return lines


def _table(
    names: Sequence[str],
    pair: tuple[str, str],
    by_server: Mapping[str, Sequence[Mapping[str, Any]]],
) -> list[str]:
    """Return a table of metrics both servers hold, one line each."""
    base, other = pair
    lines = [
        f'| Metric | {base} | sessions | spread | {other} | sessions | spread | '
        f'{other} / {base} | apart |',
        '|---|---|---|---|---|---|---|---|---|',
    ]
    for name in names:
        cells = []
        figures = {}
        for server in pair:
            sessions = [summary[name] for summary in by_server[server] if name in summary]
            figure, spread, centers = brand_figure(sessions)
            figures[server] = (figure, centers)
            cells.append(f'{format_figure(figure)} | {len(sessions)} | {100 * spread:.1f}%')
        baseline = figures[base][0]
        ratio = figures[other][0] / baseline if baseline != 0 else None
        verdict = apart(figures[base][1], figures[other][1])
        lines.append(f'| `{name}` | {" | ".join(cells)} | {format_figure(ratio)} | {verdict} |')
    return lines


def _kind(metric: str) -> str:
    """Name what an import metric measures, for counting those one server alone holds."""
    for prefix in (PHASE_PREFIX, INVOCATION_PREFIX):
        if metric.startswith(prefix):
            return prefix.rstrip('.') + '.' + metric[len(prefix) :].split(':')[0].split('.')[0]
    return metric


def import_summary(content: Mapping[str, Any]) -> dict[str, Any]:
    """Summarize a file's full imports alone, as `benchmarks.compare.summarize` does.

    Parameters:
        content: The result file.

    Returns:
        Each import metric's summary over the `IMPORT_KIND` runs, by name.
    """
    # Imported here: benchmarks.compare imports this module.
    from benchmarks.compare import summarize

    runs = [run for run in content['runs'] if run['kind'] == IMPORT_KIND]
    return {
        name: summary
        for name, summary in summarize({**content, 'runs': runs}).items()
        if name.startswith('import.')
    }


def render_import_brands(results: Sequence[tuple[Path, Mapping[str, Any]]]) -> str:
    """Render import sessions of two servers side by side.

    Parameters:
        results: Each result file's path and content.

    Returns:
        The Markdown: the sessions table, the headline table, the table of every phase,
        step and invocation both servers timed, and the count of the import metrics only
        one server holds, by kind.

    Raises:
        ResultError: If the files are not sessions of one comparison, a file records
            `MEASUREMENT_KEY` as anything but an object, or a file's imports were held to
            no memory scope.
    """
    for path, content in results:
        environment = content['environment']
        if MEASUREMENT_KEY not in environment:
            continue
        measurement = environment[MEASUREMENT_KEY]
        if not isinstance(measurement, dict):
            raise ResultError(
                f'{path.name} records {MEASUREMENT_KEY} as {measurement!r}, not as an object '
                f'naming {SCOPE_LIMIT}'
            )
        if measurement.get(SCOPE_LIMIT) is None:
            raise ResultError(
                f'{path.name} holds imports held to no memory scope: time MySQL for a '
                f'comparison with {SCOPED_BY}'
            )
    servers = check_brands(
        results,
        kind=IMPORT_KIND,
        required=REQUIRED_KEYS,
        shared=SHARED_KEYS,
        scoped_by=SCOPED_BY,
    )
    pair = ordered_servers(servers)
    base, other = pair
    by_server: dict[str, list[Mapping[str, Any]]] = {server: [] for server in pair}
    for server, (_path, content) in zip(servers, results, strict=True):
        by_server[server].append(import_summary(content))
    held = {
        server: set().union(*(set(summary) for summary in by_server[server])) for server in pair
    }
    both = held[base] & held[other]
    headline = [name for name in HEADLINE_METRICS if name in both]
    steps = sorted(name for name in both if name.startswith((PHASE_PREFIX, INVOCATION_PREFIX)))
    lines = [*_session_rows(results, servers), '', '### Headline', '']
    lines += _table(headline, pair, by_server)
    lines += ['', '### Every phase, step and invocation both timed', '']
    lines += _table(steps, pair, by_server)
    lines.append('')
    lines.append(
        "Each server's figure is the median of its sessions' medians over their runs; its "
        "spread is the sessions' range over that figure, or one session's own spread."
    )
    for server in pair:
        counterpart = other if server == base else base
        alone = sorted(held[server] - held[counterpart])
        if len(alone) == 0:
            continue
        kinds: dict[str, int] = {}
        for name in alone:
            kinds[_kind(name)] = kinds.get(_kind(name), 0) + 1
        lines.append('')
        lines.append(f'{len(alone)} import metrics are held by the {server} sessions alone:')
        lines.extend(f'- `{kind}`: {count}' for kind, count in sorted(kinds.items()))
    return '\n'.join(lines) + '\n'


def render_brands(
    results: Sequence[tuple[Path, Mapping[str, Any]]], summaries: Sequence[Mapping[str, Any]]
) -> str:
    """Render sessions of two servers side by side, by the kinds of runs every file holds.

    Parameters:
        results: Each result file's path and content.
        summaries: Each file's metrics, in the same order.

    Returns:
        The web comparison (`benchmarks.web_brands.render_brands`) when every file holds
        web runs, then the import comparison (`render_import_brands`) when every file
        holds import runs.

    Raises:
        ResultError: If not every file holds web runs and not every file holds import
            runs, or as either comparison refuses the files.
    """
    holding = {
        kind: all(any(run['kind'] == kind for run in content['runs']) for _, content in results)
        for kind in (web_brands.WEB_KIND, IMPORT_KIND)
    }
    if not any(holding.values()):
        raise ResultError(
            'a comparison of brands sets web runs or import runs side by side: not every '
            'file holds web runs, and not every file holds import runs'
        )
    parts = []
    if holding[web_brands.WEB_KIND]:
        parts.append(web_brands.render_brands(results, summaries))
    if holding[IMPORT_KIND]:
        parts.append(render_import_brands(results))
    return '\n'.join(parts)
