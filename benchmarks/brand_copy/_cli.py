"""The ``python -m benchmarks.brand_copy`` command."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchmarks.app_servers import ServerError
from benchmarks.bench_server import SERVER_TOML, MysqlServer, load_server_config
from benchmarks.bench_server import server_environment as mysql_environment
from benchmarks.brand_copy._definition import (
    DEFINITION_FILE,
    ROWS_DIR,
    CopyError,
    SchemaDefinition,
)
from benchmarks.brand_copy._dump import dump_schema
from benchmarks.brand_copy._layout import (
    APPLICATION_LAYOUT,
    ApplicationLayout,
    stored_text_problems,
)
from benchmarks.brand_copy._mysql_load import (
    drop_reload,
    load_mysql,
    read_mysql_completion,
    reload_schema,
    schema_exists,
)
from benchmarks.brand_copy._pg_layout import copy_layout
from benchmarks.brand_copy._pg_types import (
    C_COLLATION,
    DEFAULT_TEXT_COLLATION,
    TextCollation,
)
from benchmarks.brand_copy._postgres import (
    DEFAULT_DATABASE,
    PostgresLoadOptions,
    load_postgresql,
    pending_saved_rows,
    read_postgres_completion,
)
from benchmarks.brand_copy._profile import (
    FACTS_FILE,
    PROFILE_FILE,
    measure_profile,
    write_profile,
)
from benchmarks.brand_copy._record import (
    VERIFIED_DIR,
    completion_problems,
    dump_fingerprint,
    file_digest,
    forget_verifications,
    write_verification,
)
from benchmarks.brand_copy._sizes import (
    format_sizes,
    mysql_sizes,
    postgres_sizes,
    size_metrics,
)
from benchmarks.brand_copy._text_profile import TextProfile
from benchmarks.brand_copy._timings import METRIC_PREFIX, LoadTimings
from benchmarks.brand_copy._verify import (
    application_layout_problems,
    collation_problems,
    compare,
    digest_mysql,
    digest_postgresql,
    mysql_bitwise,
    mysql_structure_problems,
    postgres_structure_problems,
    postgres_text_collations,
    read_postgres_catalog,
)
from benchmarks.pg_server import PostgresServer, load_postgres_config
from benchmarks.pg_server import server_environment as postgres_environment
from benchmarks.results import (
    SCALES,
    SIDES,
    Label,
    ResultError,
    append_runs,
    host_environment,
    make_label,
    new_run,
    require_appendable,
)
from opus_import.importdb.pg_layout.statements import column_type_clause

if TYPE_CHECKING:
    from collections.abc import Sequence

    from benchmarks.brand_copy._sizes import TableSize

#: The run kind a load records.
RUN_KIND = 'brand_load'

#: The brand a PostgreSQL load's result file is labeled with.
POSTGRESQL_BRAND = 'postgresql'

#: The copies `sizes` can read.
SERVERS = ('source', 'reload', 'postgresql')


def _mysql_server() -> MysqlServer:
    """Return the owned MySQL server, refusing one that is not running."""
    config, _ = load_server_config()
    server = MysqlServer(config)
    if not server.is_running():
        raise CopyError(
            'the owned MySQL server is not running: python -m benchmarks.bench_server start'
        )
    return server


def _postgres_server(server_file: Path) -> PostgresServer:
    """Return the owned PostgreSQL server ``server_file`` names, refusing one not running."""
    server = PostgresServer(load_postgres_config(server_file))
    if not server.is_running():
        raise CopyError(
            'the owned PostgreSQL server is not running: python -m benchmarks.pg_server start'
        )
    return server


def _label(args: argparse.Namespace, brand: str) -> Label:
    """Build a load's result label from the command line, with its brand."""
    label = make_label(
        pr=args.pr, side=args.side, scale=args.scale, session=args.session, date=args.date
    )
    return dataclasses.replace(label, brand=brand)


def _environment(label: Label, server_environment: dict[str, Any]) -> dict[str, Any]:
    """Return the environment a load's run records, refusing a label that cannot take it.

    Parameters:
        label: The load's result label.
        server_environment: The server's facts.

    Returns:
        The host's facts and the server's.

    Raises:
        ResultError: If the label's result file exists and would refuse the run
            (`require_appendable`), which is checked before the load changes anything.
    """
    environment = {**host_environment(), **server_environment}
    require_appendable(label, environment)
    return environment


def _record(
    label: Label,
    environment: dict[str, Any],
    timings: LoadTimings,
    sizes: dict[str, TableSize],
    wall_seconds: float,
    details: dict[str, Any],
) -> Path:
    """Append one load's run to its label's result file, with its `_environment`."""
    run = new_run(RUN_KIND)
    run['metrics'].update(timings.metrics())
    run['metrics'].update(size_metrics(sizes))
    run['metrics'][f'{METRIC_PREFIX}.wall_s'] = wall_seconds
    run['details'].update(details)
    run['details']['index_builds'] = timings.index_settings
    return append_runs(label, environment, [run])


def _summary(timings: LoadTimings, sizes: dict[str, TableSize], wall_seconds: float) -> str:
    """Describe a load for the terminal."""
    phases = ', '.join(f'{phase} {seconds:.3f}s' for phase, seconds in timings.phases.items())
    return f'{phases}\ntimed total {timings.total:.3f}s, wall {wall_seconds:.3f}s\n{format_sizes(sizes)}'


def _dump(args: argparse.Namespace) -> str:
    """Run the ``dump`` action."""
    definition = dump_schema(_mysql_server(), args.schema, args.dir)
    rows = sum(table.rows for table in definition.tables)
    return f'dumped {len(definition.tables)} tables, {rows} rows, {len(definition.views)} views to {args.dir}'


def _profile_path(args: argparse.Namespace) -> Path:
    """Return where the ``profile`` action writes the profile.

    Raises:
        CopyError: If that is a file the dump directory holds for another purpose: the
            definition, the facts file, a row file or a verification record.
    """
    path: Path = args.profile or args.dir / PROFILE_FILE
    resolved = path.expanduser().resolve()
    taken = {args.dir / DEFINITION_FILE, args.dir / FACTS_FILE}
    folders = (args.dir / ROWS_DIR, args.dir / VERIFIED_DIR)
    if resolved in taken or any(resolved.is_relative_to(folder) for folder in folders):
        raise CopyError(
            f'--profile {path} names a file of the dump in {args.dir}, which the profile '
            'would overwrite; name a file of its own'
        )
    return path


def _profile(args: argparse.Namespace) -> str:
    """Run the ``profile`` action."""
    definition = SchemaDefinition.load(args.dir)
    path = _profile_path(args)
    profile = measure_profile(_mysql_server(), args.dir, definition)
    write_profile(profile, path, args.dir / FACTS_FILE)
    TextProfile.load(path)
    counts: dict[str, int] = {}
    for columns in profile.profile['tables'].values():
        for entry in columns.values():
            counts[entry['order']] = counts.get(entry['order'], 0) + 1
    return f'wrote {path} and {args.dir / FACTS_FILE}: {counts}'


def _text_profile(
    args: argparse.Namespace, definition: SchemaDefinition
) -> tuple[Path, TextProfile]:
    """Return the text profile the command names, and its path.

    Raises:
        CopyError: If it does not exist, is not a text profile, or profiles another
            schema than the dump's.
    """
    path: Path = args.profile or args.dir / PROFILE_FILE
    if not path.exists():
        raise CopyError(f'{path} does not exist: run the profile action first')
    try:
        profile = TextProfile.load(path)
    except ValueError as error:
        raise CopyError(f'{path} is not a text profile: {error}') from error
    if profile.schema != definition.schema:
        raise CopyError(
            f'{path} profiles schema {profile.schema}, not {definition.schema}, the schema '
            f'dumped in {args.dir}'
        )
    return path, profile


def _text_options(args: argparse.Namespace) -> TextCollation | None:
    """Return the one text collation the command names, or None for the application layout.

    Raises:
        CopyError: If the application layout is given with any collation option, even
            one naming the default.
    """
    if args.application_layout:
        if len(args.collation_options) > 0:
            raise CopyError(
                f'--application-layout gives each text column the collation of its class; '
                f'it takes no {", ".join(args.collation_options)}'
            )
        return None
    return TextCollation(
        name=args.text_collation,
        icu_locale=args.icu_locale,
        deterministic=not args.nondeterministic,
    )


def _layout_details(layout: ApplicationLayout, collations: dict[str, Any]) -> dict[str, Any]:
    """Return the entries a load and a verification record of the application layout hold."""
    return {
        **layout.to_record(),
        'column_class_counts': layout.counts(),
        'collations': collations,
        'mult_id_types': layout.mult_id_types(),
    }


def _load_postgresql(args: argparse.Namespace) -> str:
    """Run the ``load-postgresql`` action."""
    text_collation = _text_options(args)
    definition = SchemaDefinition.load(args.dir)
    layout = None if text_collation is not None else ApplicationLayout.read(args.dir, definition)
    collation = C_COLLATION if text_collation is None else text_collation
    profile_path, profile = _text_profile(args, definition)
    label = _label(args, POSTGRESQL_BRAND)
    options = PostgresLoadOptions(
        database=args.database,
        replace=args.replace,
        text_collation=collation,
        logged_rows=args.logged_rows,
        profile_digest=file_digest(profile_path),
        layout=layout,
    )
    server = _postgres_server(args.server_file)
    with server.held():
        environment = _environment(label, postgres_environment(server))
        load = load_postgresql(
            server,
            args.dir,
            definition,
            profile,
            options,
            before_change=lambda: forget_verifications(args.dir, args.database),
        )
        sizes = postgres_sizes(server, args.database, definition)
    details: dict[str, Any] = {
        'source_schema': definition.schema,
        'database': args.database,
        'copy_dir': str(args.dir),
        'text_collation': collation.name if layout is None else APPLICATION_LAYOUT,
        'rows_logged': args.logged_rows,
        'wal_bytes': load.wal_bytes,
        'wal_phase_bytes': load.wal_phase_bytes,
        'wal_skip_threshold': load.wal_skip_threshold,
        'upper_twins': load.upper_twins,
        'postgresql_types': {
            f'{table.name}.{column.name}': column_type_clause(definition.schema, column)
            for table in copy_layout(
                definition,
                roles=None if layout is None else layout.search_roles(),
                profile=profile,
                text_collation=collation,
            ).tables
            for column in table.columns
        },
    }
    if layout is None:
        details['text_collation_definition'] = load.text_collation
    else:
        details.update(_layout_details(layout, load.collations))
    path = _record(label, environment, load.timings, sizes, load.wall_seconds, details)
    form = 'rows logged' if args.logged_rows else 'rows not logged'
    phases = ', '.join(f'{phase} {count}' for phase, count in load.wal_phase_bytes.items())
    return (
        f'{_summary(load.timings, sizes, load.wall_seconds)}\n'
        f'{form}, WAL {load.wal_bytes} bytes ({phases}), '
        f'{_describe_text(load.text_collation, layout, load.collations)}\n'
        f'recorded in {path}'
    )


def _describe_text(
    collation: dict[str, Any], layout: ApplicationLayout | None, collations: dict[str, Any]
) -> str:
    """Describe a copy's text columns for the terminal: one collation, or the layout's classes.

    Parameters:
        collation: The definition of the one text collation.
        layout: The application layout, or None.
        collations: In the application layout, each text class's collation definition.

    Returns:
        ``text collation`` and the collation, or ``application layout`` with the count of
        columns of each class and each text class's collation.
    """
    if layout is None:
        return f'text collation {_describe_collation(collation)}'
    counts = ', '.join(f'{name} {count}' for name, count in layout.counts().items())
    named = '; '.join(
        f'{name} {_describe_collation(definition)}' for name, definition in collations.items()
    )
    return f'application layout: columns by class {counts}; {named}'


def _describe_collation(definition: dict[str, Any]) -> str:
    """Describe a collation's definition for the terminal.

    Parameters:
        definition: The definition (`benchmarks.brand_copy._pg_types.collation_definition`).

    Returns:
        Its qualified name, then its provider, locale, determinism and version.
    """
    determinism = 'deterministic' if definition['deterministic'] else 'nondeterministic'
    version = definition['version'] or 'no version'
    return (
        f'{definition["schema"]}.{definition["name"]} ({definition["provider"]}, '
        f'locale {definition["locale"]!r}, {determinism}, {version})'
    )


def _load_mysql(args: argparse.Namespace) -> str:
    """Run the ``load-mysql`` action."""
    definition = SchemaDefinition.load(args.dir)
    label = _label(args, 'mysql')
    server = _mysql_server()
    # Held exclusive, so that no command that takes the lock reads the reload meanwhile.
    with server.web_runs_held(exclusive=True):
        environment = _environment(label, mysql_environment(server))
        load = load_mysql(
            server,
            args.dir,
            definition,
            replace=args.replace,
            before_change=lambda: forget_verifications(args.dir),
        )
        sizes = mysql_sizes(server, load.schema)
    path = _record(
        label,
        environment,
        load.timings,
        sizes,
        load.wall_seconds,
        {'source_schema': definition.schema, 'schema': load.schema, 'copy_dir': str(args.dir)},
    )
    return f'{_summary(load.timings, sizes, load.wall_seconds)}\nrecorded in {path}'


def _drop_reload(args: argparse.Namespace) -> str:
    """Run the ``drop-reload`` action."""
    definition = SchemaDefinition.load(args.dir)
    server = _mysql_server()
    with server.web_runs_held(exclusive=True):
        forget_verifications(args.dir)
        existed = drop_reload(server, definition.schema)
    target = reload_schema(definition.schema)
    return f'dropped {target}' if existed else f'{target} did not exist'


def _absent(mysql: MysqlServer, postgres: PostgresServer, schema: str, database: str) -> list[str]:
    """Name each copy ``verify`` reads that does not exist, with the command that makes it."""
    reload = reload_schema(schema)
    absent = []
    with contextlib.closing(mysql.connect()) as connection:
        if not schema_exists(connection, schema):
            absent.append(f'the source schema {schema} on MySQL')
        if not schema_exists(connection, reload):
            absent.append(f'the reload schema {reload} on MySQL (run load-mysql)')
    with postgres.connect() as connection:
        found = connection.execute('SELECT 1 FROM pg_database WHERE datname = %s', [database])
        has_schema = found.fetchone() is not None
    if has_schema:
        with postgres.connect(database) as connection:
            found = connection.execute('SELECT 1 FROM pg_namespace WHERE nspname = %s', [schema])
            has_schema = found.fetchone() is not None
    if not has_schema:
        absent.append(
            f'the schema {schema} in PostgreSQL database {database} '
            f'(run load-postgresql --database {database})'
        )
    return absent


def _saved_rows(postgres: PostgresServer, database: str, schema: str) -> str | None:
    """Return the schema holding a web run's saved rows of a copy, while they wait to be put back.

    Parameters:
        postgres: The PostgreSQL server.
        database: The copy's database.
        schema: The copy's schema.

    Returns:
        What `benchmarks.brand_copy._postgres.pending_saved_rows` returns; None when the
        database does not exist.
    """
    with postgres.connect() as connection:
        found = connection.execute('SELECT 1 FROM pg_database WHERE datname = %s', [database])
        if found.fetchone() is None:
            return None
    with postgres.connect(database) as connection:
        return pending_saved_rows(connection, schema)


def _verify(args: argparse.Namespace) -> str:
    """Run the ``verify`` action; a difference is an error naming the copy and what differs.

    It holds MySQL's web-runs lock exclusive and PostgreSQL's harness lock from before it
    deletes the old verification record until it has written the new one, so that no load
    or drop changes a copy while it is read. A PostgreSQL copy whose rows a web run saved
    and did not put back is refused before the old record is deleted: the copy holds what
    that run wrote, and the web run that puts the rows back needs the old record.
    """
    definition = SchemaDefinition.load(args.dir)
    profile_path, profile = _text_profile(args, definition)
    mysql = _mysql_server()
    postgres = _postgres_server(args.server_file)
    with mysql.web_runs_held(exclusive=True), postgres.held():
        return _verify_held(
            args=args,
            definition=definition,
            profile_path=profile_path,
            profile=profile,
            mysql=mysql,
            postgres=postgres,
        )


def _verify_held(
    *,
    args: argparse.Namespace,
    definition: SchemaDefinition,
    profile_path: Path,
    profile: TextProfile,
    mysql: MysqlServer,
    postgres: PostgresServer,
) -> str:
    """Run ``verify`` once it holds both servers' locks (`_verify`)."""
    schema = definition.schema
    saved = _saved_rows(postgres, args.database, schema)
    if saved is not None:
        raise CopyError(
            f'schema {saved} of database {args.database} holds the rows of schema {schema} '
            'that a web run saved and did not put back, so the copy holds what that run '
            'wrote; the verification is left as it was: put the rows back by running the '
            'web benchmark on the copy again (python -m benchmarks.bench_web --brand '
            f'postgresql --database {args.database} --copy {args.dir}, with the other '
            'options of the run that saved them), then verify'
        )
    forget_verifications(args.dir, args.database)
    reload = reload_schema(schema)
    absent = _absent(mysql, postgres, schema, args.database)
    if len(absent) > 0:
        raise CopyError(
            'verify reads the source, the reload and PostgreSQL; absent: ' + '; '.join(absent)
        )
    fingerprint = dump_fingerprint(args.dir, definition)
    profile_digest = file_digest(profile_path)
    with contextlib.closing(mysql.connect()) as connection:
        reload_record = read_mysql_completion(connection, reload)
    with postgres.connect(args.database) as connection:
        postgres_record = read_postgres_completion(connection, schema)
    layout = None
    if postgres_record is not None and postgres_record.get('layout') == APPLICATION_LAYOUT:
        layout = ApplicationLayout.read(args.dir, definition)
    collation = None if postgres_record is None else postgres_record.get('text_collation')
    collation_definition = (
        None if postgres_record is None else postgres_record.get('text_collation_definition')
    )
    problems = completion_problems('reload', reload_record, {'dump': fingerprint})
    problems += completion_problems(
        'postgresql', postgres_record, {'dump': fingerprint, 'profile': profile_digest}
    )
    problems += mysql_structure_problems(mysql, definition, reload)
    problems += postgres_structure_problems(postgres, args.database, definition, profile, layout)
    layout_details: dict[str, Any] = {}
    if layout is None:
        problems += collation_problems(
            postgres_text_collations(postgres, args.database, definition), postgres_record
        )
    else:
        problems += application_layout_problems(
            read_postgres_catalog(postgres, args.database, definition),
            layout,
            postgres_record,
            schema,
        )
        with postgres.connect(args.database) as connection:
            problems += [
                f'postgresql: {line}'
                for line in stored_text_problems(connection, schema, definition, layout)
            ]
        collation = APPLICATION_LAYOUT
        assert postgres_record is not None
        layout_details = _layout_details(layout, postgres_record.get('collations', {}))
    problems += [
        f'reload (on the server): {line}' for line in mysql_bitwise(mysql, definition, reload)
    ]
    copies = {
        'source': digest_mysql(mysql, schema, definition),
        'reload': digest_mysql(mysql, reload, definition),
        'postgresql': digest_postgresql(postgres, args.database, definition, layout),
    }
    result = compare(definition, copies)
    mismatches = problems + result.mismatches
    path = write_verification(
        args.dir,
        args.database,
        {
            'source_schema': schema,
            'reload_schema': reload,
            'database': args.database,
            'text_collation': collation,
            'text_collation_definition': collation_definition,
            **layout_details,
            'dump': fingerprint,
            'profile_path': str(profile_path),
            'profile': profile_digest,
            'data_directory': str(postgres.config.datadir),
            'loads': {'reload': reload_record, 'postgresql': postgres_record},
            'mismatches': mismatches,
            'json_key_order_equal': result.json_key_order,
            'digests': result.digests,
        },
    )
    if len(mismatches) > 0:
        raise CopyError(f'the copies differ (recorded in {path}):\n' + '\n'.join(mismatches))
    tables = len(definition.tables)
    columns = sum(len(table.columns) for table in definition.tables)
    if layout is None:
        assert isinstance(collation_definition, dict)
        text = _describe_text(collation_definition, None, {})
    else:
        text = _describe_text({}, layout, layout_details['collations'])
        text += (
            ', every column of its class, every text value ASCII, no c_upper value ending in '
            'a space'
        )
    return (
        f'source, reload, postgresql ({args.database}): {tables} tables, {columns} columns '
        f'equal, every key, foreign key and view present, both loads complete; {text}; '
        f'JSON key order equal: {result.json_key_order}; recorded in {path}'
    )


def _sizes(args: argparse.Namespace) -> str:
    """Run the ``sizes`` action."""
    definition = SchemaDefinition.load(args.dir)
    if args.server == 'postgresql':
        server = _postgres_server(args.server_file)
        return format_sizes(postgres_sizes(server, args.database, definition))
    schema = definition.schema if args.server == 'source' else reload_schema(definition.schema)
    return format_sizes(mysql_sizes(_mysql_server(), schema))


_ACTIONS = {
    'dump': _dump,
    'profile': _profile,
    'load-postgresql': _load_postgresql,
    'load-mysql': _load_mysql,
    'drop-reload': _drop_reload,
    'verify': _verify,
    'sizes': _sizes,
}


def _parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    """Read the command line.

    Parameters:
        argv: The arguments, or None for the command line's.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(
        prog='python -m benchmarks.brand_copy',
        description='Copy one MySQL import into PostgreSQL value for value, and time the '
        'bulk load and index build on both servers.',
    )
    parser.add_argument(
        '--server-file',
        type=Path,
        default=SERVER_TOML,
        help='a file in the form of server.toml to read the PostgreSQL server from, in '
        'place of scenarios/server.toml, for a second PostgreSQL installation',
    )
    actions = parser.add_subparsers(dest='action', required=True)

    def add(name: str, help_: str) -> argparse.ArgumentParser:
        """Add one action, every one of which names the dump directory."""
        action = actions.add_parser(name, help=help_)
        action.add_argument('--dir', type=Path, required=True, help='the dump directory')
        return action

    def labeled(action: argparse.ArgumentParser) -> None:
        """Add the result label's parts."""
        action.add_argument('--scale', choices=SCALES, required=True)
        action.add_argument('--side', choices=SIDES, required=True)
        action.add_argument('--pr', required=True)
        action.add_argument('--session', required=True)
        action.add_argument('--date', default=None)

    dump = add('dump', "write a MySQL schema's definition and rows (MySQL running)")
    dump.add_argument('--schema', required=True, help='the MySQL schema, which is only read')
    profile = add('profile', 'measure the text profile (MySQL running, with the source)')
    profile.add_argument('--profile', type=Path, default=None, help='where to write it')
    load_pg = add('load-postgresql', 'load the dump into PostgreSQL (PostgreSQL running)')
    load_pg.add_argument('--profile', type=Path, default=None, help='the text profile to read')
    load_pg.add_argument('--database', default=DEFAULT_DATABASE)
    load_pg.add_argument('--replace', action='store_true', help='drop the schema first')
    load_pg.add_argument(
        '--logged-rows',
        action='store_true',
        help='commit each table before copying its rows, so that rows and indexes are '
        'written to the WAL',
    )
    load_pg.add_argument(
        '--text-collation',
        default=None,
        help=f'the collation of every text column (default: {DEFAULT_TEXT_COLLATION}); '
        'without --icu-locale the database must have it, with it the load creates it',
    )
    load_pg.add_argument(
        '--icu-locale',
        default=None,
        metavar='LOCALE',
        help="create --text-collation in the copy's schema, before any table, as an ICU "
        'collation of this locale, such as und-u-ks-level1',
    )
    load_pg.add_argument(
        '--nondeterministic',
        action='store_true',
        help='make the collation --icu-locale creates nondeterministic, so that strings '
        'its locale does not tell apart are equal',
    )
    load_pg.add_argument(
        '--application-layout',
        action='store_true',
        help='lay the copy out as the web application runs on it, in place of one text '
        'collation: ASCII and string-search columns in "C" with an upper() twin of each '
        'index on them, every other text column in a nondeterministic ICU collation the '
        'load creates, date-and-time columns timestamptz read as UTC; fails if a text value '
        'is not ASCII or a value of the "C" columns ends in a space',
    )
    labeled(load_pg)
    load_my = add('load-mysql', 'load the dump into a new MySQL schema (MySQL running)')
    load_my.add_argument('--replace', action='store_true', help='drop the reload first')
    labeled(load_my)
    add('drop-reload', 'drop the MySQL reload schema')
    verify = add(
        'verify', 'prove the source, the reload and a PostgreSQL copy alike (both running)'
    )
    verify.add_argument('--database', default=DEFAULT_DATABASE)
    verify.add_argument(
        '--profile', type=Path, default=None, help='the text profile the copy was loaded with'
    )
    sizes = add('sizes', "print a copy's sizes")
    sizes.add_argument('--server', choices=SERVERS, required=True)
    sizes.add_argument('--database', default=DEFAULT_DATABASE)
    args = parser.parse_args(argv)
    args.dir = args.dir.expanduser().resolve()
    args.server_file = args.server_file.expanduser()
    if args.action == 'load-postgresql':
        args.collation_options = [
            option
            for option, given in (
                ('--text-collation', args.text_collation is not None),
                ('--icu-locale', args.icu_locale is not None),
                ('--nondeterministic', args.nondeterministic),
            )
            if given
        ]
        if args.text_collation is None:
            args.text_collation = DEFAULT_TEXT_COLLATION
    return args


def main(argv: Sequence[str] | None = None) -> None:
    """Run one action.

    Parameters:
        argv: The arguments, or None for the command line's.

    Raises:
        SystemExit: With the reason, when the action fails.
    """
    args = _parse_arguments(argv)
    try:
        output = _ACTIONS[args.action](args)
    except (CopyError, ResultError, ServerError) as error:
        raise SystemExit(f'{args.action}: {error}') from error
    sys.stdout.write(output + '\n')
