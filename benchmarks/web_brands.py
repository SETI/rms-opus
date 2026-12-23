"""Set web sessions of two database servers side by side: one application, two servers.

``python -m benchmarks.compare --brands RESULT.json RESULT.json [RESULT.json ...]``
takes the result files of one or more ``bench_web`` sessions of each of two servers --
MySQL served with ``--memory-scope``, PostgreSQL with ``--brand postgresql`` -- and
prints Markdown: a table of the sessions, then one table of every web metric both
servers recorded, then a count of those only one recorded. Nothing is judged: the two
servers are not a before and an after.

A session's **server** is its label's brand and the major and minor version the result
records in ``server_version`` (`server_name`), such as ``postgresql 19.0``; a file that
records no version is its brand alone. A PostgreSQL web session's server also names the
origin of the schema it served (`served_origin`): ``postgresql 16.16 import-built`` for
a schema an import built there, ``postgresql 16.16 copy`` for a copy of a MySQL import.
So the two servers may be MySQL and one PostgreSQL, two versions of PostgreSQL, or one
PostgreSQL server serving a schema an import built beside a copy. The first, the
baseline, is MySQL when one of the two is, and otherwise the server of the first file
given.

A session's figure for a metric is its median over the session's runs (for the
concurrency scenario's p95, the pooled p95), as `benchmarks.compare.summarize` gives it.
A server's figure is the median of its sessions' figures, beside how many sessions there
are and their **spread**: the range of the sessions' figures over that median, or, for a
server with one session, that session's own spread over its runs. The ratio is the
second server's figure over the baseline's. The two are **apart** when the range of one
server's session figures does not overlap the other's; with fewer than two sessions of
either it is ``too few sessions``, since one session says nothing of a server's own
noise.

The files are refused (`check_brands`) unless they are of one change, side and scale,
each holds web runs, they are sessions of exactly two servers, each records the entries
of `REQUIRED_KEYS`, which a MySQL run records only when held to its memory scope, and
they share every entry of `SHARED_KEYS`. The sessions of one server must share the
server settings `benchmarks.results.PINNED_SERVER_SETTINGS` names, such as MySQL's
buffer pool size, and one schema served; the two servers must serve one schema too,
unless either serves a schema an import built, whose name is its own import's
(`check_served_schemas`). The PostgreSQL sessions of one version must not mix the two
origins beside a third server; the sessions of one copy server must share one copy, and
the copies of two must be loads of one dump in one layout and schema (`COPY_KEYS`).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from benchmarks.results import BRANDS, ResultError, median, parse_label, pinned_settings
from benchmarks.web_pg_served import COPY_ORIGIN, IMPORT_ORIGIN

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

#: The brands, in the order the tables give them: the baseline first.
MYSQL, POSTGRESQL = BRANDS

#: The environment entry naming the schema the application was served.
SERVED_SCHEMA = 'served_schema'

#: The environment entries every file of a comparison must record: the memory limit
#: read from the server's scope, and the schema the application was served.
REQUIRED_KEYS = ('server_scope_memory_max_bytes', SERVED_SCHEMA)

#: The environment entries every file of a comparison must share: one commit, one set of
#: scenarios and states, one server model and cache, and one memory limit. The memory
#: budget is shared too, as the web runs record it (`check_budgets`), and the schema
#: served as `check_served_schemas` says.
SHARED_KEYS = (
    'git_sha',
    'git_dirty',
    'web_scenario_hash',
    'server_model',
    'concurrency_users',
    'concurrency_only',
    'cold_states',
    'warm_states',
    'cache_backend',
    'memcached_limit_maxbytes',
    'server_scope_memory_max_bytes',
)

#: The ``served_origin`` a PostgreSQL web run records, and the word a server's name gives
#: it: a schema an import built, or a copy of a MySQL import.
ORIGIN_WORDS = {IMPORT_ORIGIN: 'import-built', COPY_ORIGIN: 'copy'}

#: The memory budget a command's runs were sized from. A file's environment holds the
#: latest command's, which an import appended under the label may have changed; a web
#: run's own is pinned in its ``web_measurement``.
BUDGET_KEY = 'server_memory_budget_bytes'

#: The entries of a PostgreSQL session's ``copy`` that two PostgreSQL servers' copies
#: must share: each server holds a copy of its own, loaded from the one dump.
COPY_KEYS = ('schema', 'layout', 'dump')

#: The run kind whose metrics are set side by side.
WEB_KIND = 'web'

#: Stands for an environment entry a result does not record.
_MISSING = object()

#: What a metric is, once its state and scenario are set aside, for counting the metrics
#: one brand alone holds: the server counter it names, or its last part.
_SERVER_COUNTER = re.compile(r'\.(server\.[^.]+)$')


def server_name(path: Path, content: Mapping[str, Any]) -> str:
    """Name the server a result file's sessions ran on.

    Parameters:
        path: The file, whose label names the brand.
        content: Its content.

    Returns:
        The brand, then the first word of the ``server_version`` the environment records
        (``postgresql 16.16``), or the brand alone when it records none.
    """
    brand = parse_label(path.name).brand
    version = content['environment'].get('server_version')
    if version is None or str(version).split() == []:
        return brand
    return f'{brand} {str(version).split()[0]}'


def served_origin(content: Mapping[str, Any]) -> str | None:
    """Return the origin of the schema a result file's web runs served.

    Parameters:
        content: The result file.

    Returns:
        The ``served_origin`` its ``web_measurement`` records: `IMPORT_ORIGIN` or
        `COPY_ORIGIN` on PostgreSQL, None on MySQL or where none is recorded.
    """
    measurement = content['environment'].get('web_measurement')
    if not isinstance(measurement, dict):
        return None
    origin = measurement.get('served_origin')
    return None if origin is None else str(origin)


def web_server_name(path: Path, content: Mapping[str, Any]) -> str:
    """Name the server a result file's web sessions ran on, with the origin they served.

    Parameters:
        path: The file, whose label names the brand.
        content: Its content.

    Returns:
        `server_name`, followed on PostgreSQL by the word `ORIGIN_WORDS` gives the
        origin (`served_origin`), such as ``postgresql 16.16 import-built``.

    Raises:
        ResultError: If a PostgreSQL file records no origin its runs served.
    """
    name = server_name(path, content)
    if parse_label(path.name).brand != POSTGRESQL:
        return name
    origin = served_origin(content)
    if origin not in ORIGIN_WORDS:
        raise ResultError(
            f'{path.name} records no served_origin in its web_measurement, so does not say '
            'whether its runs served a schema an import built or a copy: time it again'
        )
    return f'{name} {ORIGIN_WORDS[origin]}'


def check_served_schemas(
    results: Sequence[tuple[Path, Mapping[str, Any]]], servers: Sequence[str]
) -> None:
    """Refuse web sessions that did not serve the schemas a comparison sets side by side.

    Each server's sessions serve one schema. The two servers serve one schema too, as a
    MySQL schema and its PostgreSQL copy share a name, unless either serves a schema an
    import built, which is named after its own import's session.

    Parameters:
        results: Each result file's path and content.
        servers: Each file's server (`web_server_name`).

    Raises:
        ResultError: Naming the schemas, if one server's sessions served more than one,
            or the two servers served different ones where neither is import-built.
    """
    served: dict[str, set[str]] = {}
    for (_path, content), server in zip(results, servers, strict=True):
        served.setdefault(server, set()).add(str(content['environment'][SERVED_SCHEMA]))
    for server, schemas in served.items():
        if len(schemas) > 1:
            raise ResultError(f'the {server} sessions served different schemas: {sorted(schemas)}')
    import_built = any(served_origin(content) == IMPORT_ORIGIN for _path, content in results)
    together = set().union(*served.values())
    if not import_built and len(together) > 1:
        raise ResultError(
            f'the sessions differ in {SERVED_SCHEMA}: {sorted(together)}; only a schema an '
            'import built may be set beside a schema of another name'
        )


def check_origins(results: Sequence[tuple[Path, Mapping[str, Any]]]) -> None:
    """Refuse PostgreSQL web sessions of one version that mix the two origins beside a third.

    One PostgreSQL server serving a schema an import built and a copy is two servers of
    a comparison, which then has room for no other; beside MySQL or another version the
    sessions of one PostgreSQL version must all serve one origin.

    Parameters:
        results: Each result file's path and content.

    Raises:
        ResultError: Naming the version and the files of each origin.
    """
    names = [server_name(path, content) for path, content in results]
    if len(set(names)) < 2:
        return
    by_version: dict[str, dict[str | None, list[str]]] = {}
    for (path, content), name in zip(results, names, strict=True):
        if parse_label(path.name).brand == POSTGRESQL:
            by_version.setdefault(name, {}).setdefault(served_origin(content), []).append(path.name)
    for name, origins in by_version.items():
        if len(origins) > 1:
            raise ResultError(
                f'the {name} sessions mix a schema an import built with a copy beside '
                'another server: '
                + '; '.join(
                    f'{ORIGIN_WORDS.get(str(origin), origin)}: {", ".join(files)}'
                    for origin, files in origins.items()
                )
            )


def check_brands(
    results: Sequence[tuple[Path, Mapping[str, Any]]],
    *,
    kind: str = WEB_KIND,
    required: Sequence[str] = REQUIRED_KEYS,
    shared: Sequence[str] = SHARED_KEYS,
    scoped_by: str = 'bench_web --memory-scope',
) -> list[str]:
    """Refuse a set of result files that are not sessions of one comparison of two servers.

    Parameters:
        results: Each result file's path and content.
        kind: The run kind compared, which every file must hold.
        required: The environment entries every file must record.
        shared: The environment entries every file must share.
        scoped_by: The command line that records the entries of `required` on MySQL.

    Returns:
        Each file's server, in the order given: for web runs `web_server_name`, which
        names a PostgreSQL session's origin, and otherwise `server_name`.

    Raises:
        ResultError: If a file is given twice, which would count its sessions twice; the
            labels differ in change, side or scale; the files are
            sessions of one server or of more than two; a file holds no run of `kind` or
            lacks an entry of `required`; the files differ in an entry of `shared`;
            the sessions of one server differ in a setting of
            `benchmarks.results.PINNED_SERVER_SETTINGS`; the sessions of one
            PostgreSQL server name more than one copy; or two
            PostgreSQL servers' copies differ in an entry of `COPY_KEYS`. For web runs,
            also as `check_origins`, `web_server_name` and `check_served_schemas` raise.
            Each message names what differs.
    """
    resolved = [path.resolve() for path, _ in results]
    repeated = sorted({str(path) for path in resolved if resolved.count(path) > 1})
    if len(repeated) > 0:
        raise ResultError(f'a result file is given more than once: {", ".join(repeated)}')
    labels = [parse_label(path.name) for path, _ in results]
    first = labels[0]
    for (path, _), label in zip(results, labels, strict=True):
        if (label.pr, label.side, label.scale) != (first.pr, first.side, first.scale):
            raise ResultError(f'{path.name} is not of the same change, side and scale')
    web = kind == WEB_KIND
    if web:
        check_origins(results)
    name = web_server_name if web else server_name
    servers = [name(path, content) for path, content in results]
    distinct = list(dict.fromkeys(servers))
    if len(distinct) == 1:
        brand = first.brand
        other = POSTGRESQL if brand == MYSQL else f'{MYSQL} or another {POSTGRESQL} version'
        if web and brand == POSTGRESQL:
            other += ' or origin'
        raise ResultError(
            f'a comparison of brands needs a {other} session; all are of {distinct[0]}'
        )
    if len(distinct) > 2:
        raise ResultError(
            f'a comparison of brands sets two servers side by side, not {len(distinct)}: '
            + ', '.join(distinct)
        )
    for path, content in results:
        if not any(run['kind'] == kind for run in content['runs']):
            raise ResultError(f'{path.name} holds no {kind} run')
        for key in required:
            if key not in content['environment']:
                raise ResultError(
                    f'{path.name} records no {key}: time MySQL for a comparison with {scoped_by}'
                )
    environments = [content['environment'] for _, content in results]
    differing = [
        key
        for key in shared
        if any(
            environment.get(key, _MISSING) != environments[0].get(key, _MISSING)
            for environment in environments[1:]
        )
    ]
    if len(differing) > 0:
        raise ResultError('the sessions differ in ' + ', '.join(differing))
    settings: dict[str, set[str]] = {}
    for (_path, content), server in zip(results, servers, strict=True):
        settings.setdefault(server, set()).add(repr(pinned_settings(content['environment'])))
    for server, recorded in settings.items():
        if len(recorded) > 1:
            raise ResultError(
                f'the {server} sessions ran with different server settings: {sorted(recorded)}'
            )
    if web:
        check_served_schemas(results, servers)
    copies: dict[str, list[Any]] = {}
    for (path, content), server in zip(results, servers, strict=True):
        if parse_label(path.name).brand == POSTGRESQL and served_origin(content) != IMPORT_ORIGIN:
            copies.setdefault(server, []).append(content['environment'].get('copy'))
    for server, served in copies.items():
        if len({repr(copy) for copy in served}) > 1:
            raise ResultError(
                f'the {server} sessions served different copies: '
                f'{sorted({repr(copy) for copy in served})}'
            )
    dumps = {
        repr({key: (served[0] or {}).get(key) for key in COPY_KEYS}) for served in copies.values()
    }
    if len(dumps) > 1:
        raise ResultError(
            f'the PostgreSQL servers served copies of different dumps, layouts or schemas: '
            f'{sorted(dumps)}'
        )
    return servers


def web_budget(environment: Mapping[str, Any]) -> Any:
    """Return the memory budget a result file's web runs were sized from.

    Parameters:
        environment: The file's environment.

    Returns:
        The `BUDGET_KEY` its ``web_measurement`` records; for a file whose
        ``web_measurement`` records none, the environment's own, or None where that is
        absent too.
    """
    measurement = environment.get('web_measurement')
    if isinstance(measurement, dict) and BUDGET_KEY in measurement:
        return measurement[BUDGET_KEY]
    return environment.get(BUDGET_KEY)


def check_budgets(results: Sequence[tuple[Path, Mapping[str, Any]]]) -> None:
    """Refuse a set of result files whose web runs were sized from different memory budgets.

    Parameters:
        results: Each result file's path and content.

    Raises:
        ResultError: If two files' budgets (`web_budget`) differ, naming each file's.
    """
    budgets = {path.name: web_budget(content['environment']) for path, content in results}
    if len({repr(budget) for budget in budgets.values()}) > 1:
        raise ResultError(
            f'the sessions differ in {BUDGET_KEY}, as their web runs record it: '
            + ', '.join(f'{name} {budget!r}' for name, budget in budgets.items())
        )


def ordered_servers(servers: Sequence[str]) -> tuple[str, str]:
    """Return the two servers of a comparison, the baseline first.

    Parameters:
        servers: Each file's server, in the order given, as `check_brands` returns them.

    Returns:
        The MySQL server and the other when one is MySQL's; otherwise the first file's
        server and the other.
    """
    distinct = list(dict.fromkeys(servers))
    mysql = [server for server in distinct if server.split()[0] == MYSQL]
    base = mysql[0] if len(mysql) == 1 else distinct[0]
    other = next(server for server in distinct if server != base)
    return base, other


def format_figure(value: float | None) -> str:
    """Format a figure to four significant digits, or a dash for none."""
    if value is None:
        return '-'
    if value != 0 and (abs(value) >= 1e6 or abs(value) < 1e-3):
        return f'{value:.3e}'
    return f'{value:.4g}'


def brand_figure(summaries: Sequence[Any]) -> tuple[float, float, list[float]]:
    """Combine one server's sessions' summaries of a metric.

    Parameters:
        summaries: Each session's summary, with the ``center`` and ``spread``
            `benchmarks.compare.summarize` gives it.

    Returns:
        The median of the sessions' centers; their range over that median, or the one
        session's own spread; and the centers.
    """
    centers = [float(summary.center) for summary in summaries]
    middle = median(centers)
    if len(centers) == 1:
        return middle, float(summaries[0].spread), centers
    if middle == 0:
        return middle, 0.0 if max(centers) == min(centers) else float('inf'), centers
    return middle, (max(centers) - min(centers)) / abs(middle), centers


def apart(base: Sequence[float], other: Sequence[float]) -> str:
    """Say whether two servers' session figures lie apart.

    Parameters:
        base: The baseline's session figures.
        other: The other server's.

    Returns:
        ``yes`` when neither range overlaps the other, ``no`` when they overlap, and
        ``too few sessions`` when either server has fewer than two.
    """
    if len(base) < 2 or len(other) < 2:
        return 'too few sessions'
    separate = max(base) < min(other) or max(other) < min(base)
    return 'yes' if separate else 'no'


def metric_kind(metric: str) -> str:
    """Name what a metric measures, its state and scenario set aside.

    Parameters:
        metric: A web metric's name.

    Returns:
        The server counter it names (``server.<counter>``), or its last part.
    """
    counter = _SERVER_COUNTER.search(metric)
    return counter.group(1) if counter is not None else metric.rsplit('.', 1)[-1]


def _largest(content: Mapping[str, Any], path: Sequence[str]) -> float | None:
    """Return the largest value a nested details entry takes over a file's web runs.

    Parameters:
        content: The result file.
        path: The keys under each run's details: the last may be ``*``, which takes every
            entry of the mapping above it, each read by the key after it.

    Returns:
        The largest value found, or None when no run records one.
    """
    found: list[float] = []
    for run in content['runs']:
        if run['kind'] != WEB_KIND:
            continue
        values: list[Any] = [run['details']]
        for key in path:
            if key == '*':
                values = [entry for value in values for entry in value.values()]
            else:
                values = [value[key] for value in values if key in value]
        found.extend(float(value) for value in values)
    return max(found) if len(found) > 0 else None


def _session_rows(
    results: Sequence[tuple[Path, Mapping[str, Any]]], servers: Sequence[str]
) -> list[str]:
    """Return the sessions table.

    Parameters:
        results: Each result file's path and content.
        servers: Each file's server.

    Returns:
        The table's lines: each file's server, schema served (`served_description`), web
        runs, range of load averages, memory limit, largest ``memory.peak`` and largest
        pages left cached by a cold start.
    """
    lines = [
        '| File | Server | Schema served | Runs | Load average | memory.max | '
        'Largest memory.peak | Most pages cached after a cold start |',
        '|---|---|---|---|---|---|---|---|',
    ]
    for (path, content), server in zip(results, servers, strict=True):
        runs = [run for run in content['runs'] if run['kind'] == WEB_KIND]
        loads = [float(run['load_average_1m']) for run in runs]
        cold = _largest(content, ['cold_start', '*', 'cached_pages_after_eviction'])
        lines.append(
            f'| {path.name} | {server} | {served_description(content)} | {len(runs)} | '
            f'{min(loads):.2f} to {max(loads):.2f} | '
            f'{content["environment"]["server_scope_memory_max_bytes"]} | '
            f'{format_figure(_largest(content, ["memory_scope", "peak_bytes"]))} | {format_figure(cold)} |'
        )
    return lines


def served_description(content: Mapping[str, Any]) -> str:
    """Describe the schema a result file's web runs served, for the sessions table.

    Parameters:
        content: The result file.

    Returns:
        The schema; on PostgreSQL, after the word `ORIGIN_WORDS` gives its origin, and
        followed by the database holding it.
    """
    environment = content['environment']
    schema = f'`{environment[SERVED_SCHEMA]}`'
    origin = served_origin(content)
    if origin is None:
        return schema
    database = environment['web_measurement'].get('served_database')
    return f'{ORIGIN_WORDS.get(origin, origin)} {schema} in `{database}`'


def render_brands(
    results: Sequence[tuple[Path, Mapping[str, Any]]], summaries: Sequence[Mapping[str, Any]]
) -> str:
    """Render sessions of two servers side by side.

    Parameters:
        results: Each result file's path and content.
        summaries: Each file's metrics, in the same order, each with the ``center`` and
            ``spread`` `benchmarks.compare.summarize` gives it.

    Returns:
        The Markdown: the sessions table; a table of every web metric both servers hold,
        with each server's figure, sessions and spread, the ratio of the second's to the
        baseline's and whether the two are apart; and the count of the web metrics only
        one server holds, by kind.

    Raises:
        ResultError: If the files are not sessions of one comparison (`check_brands`),
            or their web runs were sized from different memory budgets (`check_budgets`).
    """
    servers = check_brands(results)
    check_budgets(results)
    base, other = ordered_servers(servers)
    pair = (base, other)
    by_server: dict[str, list[Mapping[str, Any]]] = {server: [] for server in pair}
    for server, summary in zip(servers, summaries, strict=True):
        by_server[server].append(
            {name: value for name, value in summary.items() if name.startswith('web.')}
        )
    held = {
        server: set().union(*(set(summary) for summary in by_server[server])) for server in pair
    }
    lines = [*_session_rows(results, servers), '']
    lines += [
        f'| Metric | {base} | sessions | spread | {other} | sessions | spread | '
        f'{other} / {base} | apart |',
        '|---|---|---|---|---|---|---|---|---|',
    ]
    for name in sorted(held[base] & held[other]):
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
            kinds[metric_kind(name)] = kinds.get(metric_kind(name), 0) + 1
        lines.append('')
        lines.append(f'{len(alone)} web metrics are held by the {server} sessions alone:')
        lines.extend(f'- `{kind}`: {count}' for kind, count in sorted(kinds.items()))
    return '\n'.join(lines) + '\n'
