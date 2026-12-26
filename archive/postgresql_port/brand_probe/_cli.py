"""``python -m benchmarks.brand_probe``: run a session, show what it would send, or compare."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchmarks import brand_copy, query_capture
from benchmarks.app_servers import ServerError
from benchmarks.bench_server import MysqlServer, load_server_config
from benchmarks.brand_copy import CopyError, pending_saved_rows
from benchmarks.brand_probe._catalog import (
    mysql_session_setup,
    names_schema,
    probe_blocks,
    select_blocks,
)
from benchmarks.brand_probe._compare import check_sessions, compare_sessions, load_sessions
from benchmarks.brand_probe._render import render, resolve_scratch
from benchmarks.brand_probe._script import (
    BRANDS,
    DEFAULT_SCRATCH_SCHEMA,
    DIALECTS,
    MYSQL,
    TIMEOUT_SETTING,
    Script,
    describe_session,
)
from benchmarks.brand_probe._session import (
    BASELINE,
    PASSES,
    WARM,
    ProbeError,
    Session,
    SessionPlan,
    Variant,
    require_running,
    statement_counts,
)
from benchmarks.brand_probe._targets import MysqlTarget, PostgresTarget
from benchmarks.pg_dialect import TextProfile
from benchmarks.pg_server import PostgresServer, load_postgres_config
from benchmarks.results import (
    REPO_ROOT,
    SCALES,
    SCENARIOS_DIR,
    SIDES,
    ResultError,
    append_runs,
    host_environment,
    make_label,
    portable,
    require_appendable,
    scenario_hash,
)
from benchmarks.sides import Side, SideError
from benchmarks.web_pg_served import MAX_IDENTIFIER_BYTES
from benchmarks.web_postgresql import require_verified_load, require_verified_server
from benchmarks.web_scenarios import WEB_TOML, load_web_config

if TYPE_CHECKING:
    from collections.abc import Sequence

    from benchmarks.brand_copy import VerifiedCopy
    from benchmarks.brand_probe._catalog import ProbeBlock
    from benchmarks.brand_probe._targets import Target

#: The planner variants and the cold-start limits, as data.
VARIANTS_TOML = SCENARIOS_DIR / 'brand_probe.toml'

#: The PostgreSQL database the copy creates, unless a session names another.
DEFAULT_DATABASE = 'opus_probe'

#: Which MySQL schema of a verified copy a MySQL session times: the copy's reload, made
#: by the same bulk load as the PostgreSQL copy, or the schema the import built.
RELOAD = 'reload'
SOURCE = 'source'
MYSQL_COPIES = (RELOAD, SOURCE)


def load_variants(path: Path = VARIANTS_TOML) -> tuple[Variant, ...]:
    """Read the planner variants.

    Parameters:
        path: The file, a ``[[variants]]`` array whose entries have a ``name``, a
            ``brand``, the ``passes`` they are timed in and a ``settings`` table.

    Returns:
        The variants, in file order.

    Raises:
        ValueError: If ``variants`` is not an array of tables, or an entry lacks a part,
            names an unknown brand or pass, is named as the server as configured is,
            repeats a name, or sets `benchmarks.brand_probe._script.TIMEOUT_SETTING`,
            which the probe sets and lifts around each statement that carried a limit.
    """
    with path.open('rb') as stream:
        entries = tomllib.load(stream).get('variants', [])
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError(f'{path}: variants must be an array of tables')
    variants: list[Variant] = []
    for entry in entries:
        name = str(entry.get('name', ''))
        passes = tuple(str(value) for value in entry.get('passes', []))
        if name in ('', BASELINE) or any(variant.name == name for variant in variants):
            raise ValueError(f'{path}: a variant needs a name of its own, not {name!r}')
        if entry.get('brand') not in BRANDS:
            raise ValueError(f'{path}: variant {name} has brand {entry.get("brand")!r}')
        if len(passes) == 0 or not set(passes) <= set(PASSES):
            raise ValueError(f'{path}: variant {name} has passes {list(passes)}')
        settings = entry.get('settings')
        if not isinstance(settings, dict) or len(settings) == 0:
            raise ValueError(f'{path}: variant {name} has no settings')
        if TIMEOUT_SETTING in settings:
            raise ValueError(
                f'{path}: variant {name} sets {TIMEOUT_SETTING}, which the probe sets and '
                'lifts around each statement that carried a limit'
            )
        variants.append(
            Variant(
                name=name,
                brand=str(entry['brand']),
                settings={str(key): str(value) for key, value in settings.items()},
                passes=passes,
            )
        )
    return tuple(variants)


def load_cold_start_limits(path: Path = VARIANTS_TOML) -> dict[str, dict[str, int]]:
    """Read the limits that say whether a cold start was cold.

    Parameters:
        path: The file, whose ``[cold_start.<brand>]`` tables each give a figure a cold
            start of that brand reports and the largest value it may have.

    Returns:
        Per brand, each figure's limit.

    Raises:
        ValueError: If ``cold_start`` is not a table, a table names an unknown brand, or a
            limit is not a whole number of zero or more.
    """
    with path.open('rb') as stream:
        tables = tomllib.load(stream).get('cold_start', {})
    if not isinstance(tables, dict):
        raise ValueError(f'{path}: cold_start must be a table')
    limits: dict[str, dict[str, int]] = {}
    for brand, figures in tables.items():
        if brand not in BRANDS or not isinstance(figures, dict):
            raise ValueError(f'{path}: [cold_start.{brand}] is not a table of a brand')
        for name, value in figures.items():
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f'{path}: cold_start.{brand}.{name} is {value!r}')
        limits[brand] = {str(name): int(value) for name, value in figures.items()}
    return limits


def cold_start_limit(limits: dict[str, dict[str, int]], brand: str, figure: str) -> int:
    """Return the limit of the figure a brand's cold start is checked by.

    Parameters:
        limits: What `load_cold_start_limits` read.
        brand: The session's brand.
        figure: The figure its target reports (its ``COLD_FIGURE``).

    Returns:
        The limit.

    Raises:
        ValueError: If the file gives no limit for it: a session never runs a cold pass
            it cannot check.
    """
    if brand not in limits or figure not in limits[brand]:
        raise ValueError(f'{VARIANTS_TOML.name} sets no cold_start.{brand}.{figure}')
    return limits[brand][figure]


def sha256_of(path: Path) -> str:
    """Return a file's SHA-256 in hexadecimal.

    Parameters:
        path: The file.

    Returns:
        The digest.
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verified_copy(directory: Path, database: str) -> VerifiedCopy:
    """Return a copy whose three-way verification is clean, or refuse it.

    Parameters:
        directory: The copy's dump directory.
        database: The PostgreSQL database the copy was loaded into.

    Returns:
        The copy: its MySQL source and reload schemas, its PostgreSQL database and the
        collation of its text columns there.

    Raises:
        CopyError: If the directory holds no clean verification of the source, the reload
            and that database (`benchmarks.brand_copy.read_verified_copy`).
    """
    return brand_copy.read_verified_copy(directory, database)


def _blocks(
    args: argparse.Namespace,
) -> tuple[list[query_capture.Block], list[ProbeBlock], TextProfile, VerifiedCopy]:
    """Read the verified copy, its profile and the capture, and select the blocks asked for.

    The profile is the file the copy was verified with, read once; its bytes must have the
    digest the verification recorded, so the profile used is the one verified.
    """
    copy = verified_copy(args.copy, args.database)
    data = copy.profile_path.read_bytes()
    if hashlib.sha256(data).hexdigest() != copy.profile_sha256:
        raise CopyError(
            f'the text profile {copy.profile_path} changed after the copy was verified: '
            f'reload database {copy.database} and verify it again'
        )
    profile = TextProfile.from_json(data.decode('utf-8'))
    if profile.schema != copy.source_schema:
        raise CopyError(
            f'the text profile {copy.profile_path} profiles schema {profile.schema}, not '
            f'{copy.source_schema}, the schema the copy holds'
        )
    capture = query_capture.read_capture(args.capture)
    blocks = select_blocks(probe_blocks(capture, profile), args.block)
    # A kept-rows file names its block with each / written __ (`kept_rows_name`).
    ambiguous = [block.tag for block in blocks if '__' in block.tag]
    if len(ambiguous) > 0:
        raise ValueError(
            f'block tags {", ".join(ambiguous)} hold __, which would name their kept rows '
            'like those of another tag'
        )
    return capture, blocks, profile, copy


def _schema(args: argparse.Namespace, profile: TextProfile, copy: VerifiedCopy) -> str:
    """Return the schema the session's brand reads: on MySQL the copy chosen."""
    if args.brand != MYSQL:
        return profile.schema
    return copy.reload_schema if args.mysql_copy == RELOAD else copy.source_schema


def _script(
    args: argparse.Namespace,
    capture: Sequence[query_capture.Block],
    blocks: Sequence[ProbeBlock],
    profile: TextProfile,
    copy: VerifiedCopy,
) -> Script:
    """Build the brand's script from the command line.

    On MySQL's reload the connection's default schema is the reload, so an executed
    statement that names the source schema would read the source: such a capture is
    refused, naming the statements, rather than timed on the wrong rows.
    """
    schema = _schema(args, profile, copy)
    if schema != profile.schema:
        qualified = [
            statement.key
            for block in blocks
            for statement in block.executed
            if statement.mysql_select is not None
            and names_schema(statement.mysql_select, profile.schema)
        ]
        if len(qualified) > 0:
            raise ValueError(
                f'statements {", ".join(qualified)} name schema {profile.schema}, so on the '
                f'reload {schema} they would read the source; time them with --mysql-copy '
                f'{SOURCE}'
            )
    return Script(
        dialect=DIALECTS[args.brand],
        schema=schema,
        scratch_schema=args.scratch_schema,
        mysql_setup=mysql_session_setup(capture),
    )


def _target(args: argparse.Namespace, schema: str) -> Target:
    """Build the brand's server, sized and scoped by the budget, beside the other brand's.

    The session's own server is held to the budget the command names: MySQL is restarted
    in its memory scope. The other brand's is only checked to be stopped.
    """
    budget = args.memory_budget_gb
    mysql = MysqlServer(load_server_config(memory_budget_gb=budget)[0], memory_scope=True)
    postgresql = PostgresServer(load_postgres_config(memory_budget_gb=budget))
    if args.brand == MYSQL:
        return MysqlTarget(mysql, postgresql, schema)
    return PostgresTarget(postgresql, mysql, args.database)


def _require_live_copy(args: argparse.Namespace, target: Target, copy: VerifiedCopy) -> None:
    """Refuse to time a copy that is not the load verified, or not on the server verified.

    The live copy must be the load the verification read
    (`benchmarks.web_postgresql.require_verified_load`); the source schema holds no
    record and is not checked. A PostgreSQL copy holding rows a web run saved and did not
    put back is not the copy verified either, until that run's rows are put back.

    Parameters:
        args: The command line, whose ``--mysql-copy`` names the MySQL copy read.
        target: The session's server, held by this command.
        copy: The verified copy.

    Raises:
        ProbeError: If the server is not running (`benchmarks.brand_probe._session.require_running`).
        CopyError: If the PostgreSQL server is not the one the copy was verified on, the
            copy read holds another completion record than the one verified, or a web
            run's saved rows wait to be put back, naming the command that does it.
    """
    require_running(target)
    if isinstance(target, PostgresTarget):
        require_verified_server(copy, target.server.config.datadir)
        with target.server.connect(copy.database) as connection:
            live = brand_copy.read_postgres_completion(connection, copy.source_schema)
            saved = pending_saved_rows(connection, copy.source_schema)
        require_verified_load(copy, 'postgresql', live)
        if saved is not None:
            raise CopyError(
                f'schema {saved} of database {copy.database} holds the rows of schema '
                f'{copy.source_schema} that a web run saved and did not put back: put them '
                f'back by running python -m benchmarks.bench_web --brand postgresql '
                f'--database {copy.database} --copy {copy.directory} on the copy'
            )
    elif args.mysql_copy == RELOAD:
        with contextlib.closing(target.server.connect()) as connection:
            live = brand_copy.read_mysql_completion(connection, copy.reload_schema)
        require_verified_load(copy, 'reload', live)


def _show(args: argparse.Namespace) -> int:
    """Print what a session would send, connecting to nothing."""
    capture, blocks, profile, copy = _blocks(args)
    script = _script(args, capture, blocks, profile, copy)
    settings: dict[str, str] = {}
    if args.variant != BASELINE:
        found = [v for v in load_variants() if v.name == args.variant and v.brand == args.brand]
        if len(found) == 0:
            raise ValueError(f'no {args.brand} variant is named {args.variant}')
        settings = dict(found[0].settings)
    sys.stdout.write(describe_session(script, blocks, settings))
    return 0


def _run(args: argparse.Namespace) -> int:
    """Run one session and record it."""
    capture, blocks, profile, copy = _blocks(args)
    script = _script(args, capture, blocks, profile, copy)
    if args.brand != MYSQL and len(script.scratch_schema.encode()) > MAX_IDENTIFIER_BYTES:
        raise ValueError(
            f'the scratch schema {script.scratch_schema} is longer than PostgreSQL keeps '
            f'({MAX_IDENTIFIER_BYTES} bytes)'
        )
    if script.scratch_schema in (profile.schema, copy.source_schema, copy.reload_schema):
        raise ValueError('the scratch schema must not be a schema holding the rows')
    label = make_label(
        pr=args.pr,
        side=args.side,
        scale=args.scale,
        session=args.session,
        date=args.date,
        brand=args.brand,
    )
    repetitions = args.repetitions
    if repetitions is None:
        repetitions = load_web_config(scale=args.scale).runs[args.scale]
    passes = tuple(p for p in PASSES if p in (args.passes or PASSES))
    if WARM in passes and repetitions < 1:
        raise ValueError(f'a warm pass needs one repetition or more, not {repetitions}')
    started = datetime.datetime.now(datetime.UTC).strftime('%Y%m%dT%H%M%SZ')
    scratch_dir = label.scratch_dir / 'brand_probe' / f'{args.brand}_{started}'
    target = _target(args, script.schema)
    variants = () if args.no_variants else load_variants()
    limit = cold_start_limit(load_cold_start_limits(), args.brand, target.COLD_FIGURE)
    context: dict[str, Any] = {
        'capture': str(args.capture.resolve()),
        'capture_sha256': sha256_of(args.capture),
        'copy': str(copy.directory.resolve()),
        'profile': str(copy.profile_path.resolve()),
        'profile_sha256': copy.profile_sha256,
        'verified_loads': copy.loads,
        'schema': script.schema,
        'mysql_copy': args.mysql_copy if args.brand == MYSQL else None,
        'database': copy.database,
        'text_collation': copy.text_collation,
        'scratch_schema': script.scratch_schema,
        'blocks_selected': list(args.block) if len(args.block) > 0 else None,
        'statements': [s.catalog_entry() for block in blocks for s in block.statements],
        'counts': statement_counts(blocks),
    }
    plan = SessionPlan(
        blocks=blocks,
        passes=passes,
        repetitions=repetitions,
        variants=variants,
        scratch_dir=scratch_dir,
        beside_other_server=args.beside_other_server,
        context=context,
        cold_start_limit=limit,
    )
    with target.held():
        _require_live_copy(args, target, copy)
        environment = {
            **host_environment(),
            **Side(python=Path(sys.executable), repo_root=REPO_ROOT).environment(),
            **target.environment(),
            'probe_driver': target.driver(),
            'probe_scenario_hash': scenario_hash([VARIANTS_TOML, WEB_TOML]),
        }
        require_appendable(label, environment)
        run = Session(target, script, plan).run()
        path = append_runs(label, environment, [run])
    sys.stdout.write(f'session recorded in {path}; scratch in {portable(str(scratch_dir))}\n')
    return 0


def _compare(args: argparse.Namespace) -> int:
    """Print the comparison of sessions of both brands."""
    sessions = load_sessions(args.results)
    check_sessions(sessions)
    differences = args.differences
    if differences is None:
        first = next(s for s in sessions if s.brand != MYSQL)
        differences = resolve_scratch(str(first.details['scratch_dir'])) / 'differences'
    sys.stdout.write(render(compare_sessions(sessions), differences))
    return 0


def _common(parser: argparse.ArgumentParser) -> None:
    """Add the arguments that say what is run on which brand."""
    parser.add_argument('--brand', choices=BRANDS, required=True)
    parser.add_argument('--capture', type=Path, required=True, help='the capture file')
    parser.add_argument(
        '--copy',
        type=Path,
        required=True,
        metavar='DIR',
        help="the copy's dump directory, holding its text profile and a clean three-way "
        'verification of it',
    )
    parser.add_argument(
        '--mysql-copy',
        choices=MYSQL_COPIES,
        default=RELOAD,
        help="MySQL: time the copy's reload schema (the default), or the import-built "
        'source schema as a control',
    )
    parser.add_argument(
        '--database',
        default=DEFAULT_DATABASE,
        help=f'the PostgreSQL database holding the copy (default {DEFAULT_DATABASE})',
    )
    parser.add_argument(
        '--block',
        action='append',
        default=[],
        metavar='TAG',
        help='run only this block; repeatable',
    )
    parser.add_argument(
        '--scratch-schema',
        default=DEFAULT_SCRATCH_SCHEMA,
        help=f'where builds write (default {DEFAULT_SCRATCH_SCHEMA})',
    )


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    """Read the command line.

    Parameters:
        argv: The arguments, or None for the command line's.

    Returns:
        The parsed arguments, with ``action`` naming the action.
    """
    parser = argparse.ArgumentParser(
        prog='python -m benchmarks.brand_probe',
        description='Time captured statements on MySQL and on PostgreSQL, check that their '
        'rows are equal, and set the two side by side.',
    )
    actions = parser.add_subparsers(dest='action', required=True)
    run = actions.add_parser('run', help='run one session on one server and record it')
    _common(run)
    run.add_argument('--scale', choices=SCALES, required=True)
    run.add_argument('--side', choices=SIDES, required=True)
    run.add_argument('--pr', required=True)
    run.add_argument('--session', required=True)
    run.add_argument('--date', default=None)
    run.add_argument(
        '--memory-budget-gb',
        type=float,
        default=None,
        help="the budget the server's scope must hold it to and its restarts size it by, "
        "instead of [mysql]'s memory_budget_gb in server.toml",
    )
    run.add_argument(
        '--pass',
        dest='passes',
        action='append',
        choices=PASSES,
        default=[],
        help='make only this pass; repeatable (default: cold, then warm)',
    )
    run.add_argument(
        '--repetitions',
        type=int,
        default=None,
        help="timed executions per block in a warm pass (default: web.toml's runs for the scale)",
    )
    run.add_argument('--no-variants', action='store_true', help='leave out the planner variants')
    run.add_argument(
        '--beside-other-server',
        action='store_true',
        help="run although the other brand's owned server is running, which the result "
        'records; for development only, since the two compete',
    )
    show = actions.add_parser('show', help='print what a session sends, connecting to nothing')
    _common(show)
    show.add_argument('--variant', default=BASELINE, help='a planner variant to set up for')
    compare = actions.add_parser('compare', help='compare sessions of both brands')
    compare.add_argument('results', type=Path, nargs='+', help='result files')
    compare.add_argument(
        '--differences',
        type=Path,
        default=None,
        help="where to write rows that differ (default: the first PostgreSQL session's "
        'scratch directory)',
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the action the command line names.

    Parameters:
        argv: The arguments, or None for the command line's.

    Returns:
        The exit status: 0, or 1 with the reason on standard error.
    """
    args = parse_arguments(argv)
    actions = {'run': _run, 'show': _show, 'compare': _compare}
    try:
        return actions[args.action](args)
    except (CopyError, ProbeError, ResultError, ServerError, SideError, ValueError) as error:
        sys.stderr.write(f'brand_probe {args.action}: {error}\n')
        return 1
