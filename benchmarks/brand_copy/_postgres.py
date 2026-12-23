"""The copy's PostgreSQL load: one connection, every step timed, a completion record last.

The types, tables, indexes, twins, foreign keys and views are the import's layout rules
(`opus_import.importdb.pg_layout`), over the dump's catalog as
`benchmarks.brand_copy._pg_layout` describes it; the identities restart past the dump's
ids. ``VACUUM (FREEZE, ANALYZE)`` settles each table at the end and the table's own
autovacuum setting is reset.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import psycopg

from benchmarks.brand_copy._definition import (
    CopyError,
    KeyPart,
    SchemaDefinition,
    Table,
    views_in_order,
)
from benchmarks.brand_copy._dump import rows_file
from benchmarks.brand_copy._index_rule import (
    SortBounds,
    ddl_buffer_size,
    index_sort_bytes,
    maintenance_work_mem_kb,
    parallel_maintenance_workers,
)
from benchmarks.brand_copy._layout import (
    STORED_TEXT_FAILURE,
    ApplicationLayout,
    stored_text_problems,
)
from benchmarks.brand_copy._pg_layout import (
    copy_layout,
    index_labels,
    integer_problems,
    restart_value,
)
from benchmarks.brand_copy._pg_types import (
    C_COLLATION,
    TextCollation,
    read_collation,
)
from benchmarks.brand_copy._record import completion_record, dump_fingerprint, read_completion
from benchmarks.brand_copy._timings import PHASES, LoadTimings
from opus_import.importdb.pg_layout.column_types import (
    APPLICATION_TEXT_COLLATION,
    ColumnClass,
)
from opus_import.importdb.pg_layout.names import qualified, quote_identifier, quote_literal
from opus_import.importdb.pg_layout.statements import (
    create_statements,
    foreign_keys_statement,
    index_statement,
    restart_statement,
    validate_statements,
    view_statement,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from benchmarks.pg_dialect import TextProfile
    from benchmarks.pg_server import PostgresServer
    from opus_import.importdb.pg_layout.column_types import Collation
    from opus_import.importdb.pg_layout.layout import IndexLayout


#: The database the copy is loaded into, unless another is named.
DEFAULT_DATABASE = 'opus_probe'

#: What the schema a web run saves a copy's rows into is named after the copy's
#: (`benchmarks.web_postgresql.PostgresWeb.save_rows`).
SAVED_SUFFIX = '_bench_web_saved'

#: The table that marks a schema as one the harness made to hold saved rows; a schema of
#: that name without it is never dropped. It holds a row while the saved rows wait to be
#: put back, and is empty otherwise.
SAVED_MARK = 'bench_web_saved_mark'

#: The bytes of a row file read and sent at a time.
COPY_CHUNK = 1 << 20

#: The session time zone of a PostgreSQL load, in which it reads every date and time.
UTC_TIME_ZONE = "SET TIME ZONE 'UTC'"

#: The string mode the load's literals are written for (`quote_literal`).
STANDARD_STRINGS = 'SET standard_conforming_strings = on'


#: The line ``trace_sort`` reports as each participant's sort of an index build ends;
#: a participant of a parallel build is numbered from 0, the leader's own merge -1.
_SORT_ENDED = re.compile(r'(?:parallel )?(?:external|internal) sort of worker (-?\d+) ended')


def launched_workers(messages: list[str], *, leader_participates: bool) -> int:
    """Count the parallel workers an index build launched, from its ``trace_sort`` lines.

    A parallel build sorts in each participant, numbered from 0: the workers launched,
    and the leader too while ``parallel_leader_participation`` is on. A serial build
    sorts only as worker -1.

    Parameters:
        messages: The messages the server sent during the build.
        leader_participates: Whether ``parallel_leader_participation`` is on.

    Returns:
        The workers launched, 0 for a serial build.
    """
    participants = set()
    for message in messages:
        match = _SORT_ENDED.search(message)
        if match is not None and int(match[1]) >= 0:
            participants.add(int(match[1]))
    if len(participants) == 0:
        return 0
    return len(participants) - (1 if leader_participates else 0)


@dataclass(frozen=True)
class PostgresLoadOptions:
    """How a PostgreSQL load is run.

    Attributes:
        database: The database loaded into.
        replace: Whether to drop the schema first if it exists.
        text_collation: The collation every text column gets, created by the load when
            it has an ICU locale.
        logged_rows: Whether every row and index is written to the WAL: each table is
            created and committed before its rows are copied, and the session's
            ``wal_skip_threshold`` is raised to its largest value, so that each index
            built is written to the WAL as its transaction commits.
        profile_digest: The text profile file's digest, for the completion record.
        layout: The application layout, which replaces the one text collation, the
            profile's ``upper()`` twins and the date-and-time type by its classes'; None
            for one collation.
    """

    database: str = DEFAULT_DATABASE
    replace: bool = False
    text_collation: TextCollation = C_COLLATION
    logged_rows: bool = False
    profile_digest: str = ''
    layout: ApplicationLayout | None = None


@dataclass
class PostgresLoad:
    """What a PostgreSQL load did and how long each step took.

    Attributes:
        database: The database loaded into.
        text_collation: The definition of the text columns' collation, read from the
            catalog before the tables were created
            (`benchmarks.brand_copy._pg_types.collation_definition`); in the application
            layout, `APPLICATION_TEXT_COLLATION`'s.
        collations: In the application layout, the definition of each text class's
            collation, by class; empty otherwise.
        timings: The steps' timings and each index build's settings.
        upper_twins: Each ``<table>.<key>`` whose ``upper()`` twin was built.
        wall_seconds: The load's wall time, settings and checks included.
        wal_bytes: The WAL the server wrote from the load's start to its end.
        wal_phase_bytes: That WAL by phase (`WalMeter`).
        wal_skip_threshold: The session's ``wal_skip_threshold`` while it ran.
    """

    database: str
    text_collation: dict[str, Any] = field(default_factory=dict)
    collations: dict[str, dict[str, Any]] = field(default_factory=dict)
    timings: LoadTimings = field(default_factory=LoadTimings)
    upper_twins: list[str] = field(default_factory=list)
    wall_seconds: float = 0.0
    wal_bytes: int = 0
    wal_phase_bytes: dict[str, int] = field(default_factory=dict)
    wal_skip_threshold: str = ''


@dataclass
class WalMeter:
    """The WAL the server writes, counted phase by phase from one starting position.

    Each count is the distance the server's WAL insert position moved since the last
    one, so it holds whatever any session wrote meanwhile; a load holds the server
    (`PostgresServer.held`) so that no other harness command writes. A load counts its
    statements under the `PHASES` they are timed in, except that ``rows`` also holds the
    creation of the schema, of a collation the load creates, and of the tables, and
    ``foreign_keys`` also holds their validation.

    Attributes:
        connection: The load's connection.
        position: The insert position the next count starts from.
        phases: The bytes counted under each phase, in the order first counted.
    """

    connection: psycopg.Connection[Any]
    position: str
    phases: dict[str, int] = field(default_factory=dict)

    @classmethod
    def start(cls, connection: psycopg.Connection[Any]) -> WalMeter:
        """Begin counting at the server's current WAL insert position.

        Parameters:
            connection: The load's connection.

        Returns:
            The meter.
        """
        return cls(connection, _wal_position(connection))

    def count(self, phase: str) -> None:
        """Add the WAL written since the last count to a phase's.

        Parameters:
            phase: One of `PHASES`.

        Raises:
            ValueError: For a phase not in `PHASES`.
        """
        if phase not in PHASES:
            raise ValueError(f'unknown load phase {phase!r}')
        row = self.connection.execute(
            'SELECT position::text, pg_wal_lsn_diff(position, %s::pg_lsn) '
            'FROM pg_current_wal_insert_lsn() AS position',
            [self.position],
        ).fetchone()
        assert row is not None
        self.position = str(row[0])
        self.phases[phase] = self.phases.get(phase, 0) + int(row[1])

    @property
    def total(self) -> int:
        """The bytes counted under every phase together."""
        return sum(self.phases.values())


def _ensure_database(server: PostgresServer, database: str) -> None:
    """Create the probe's database unless it exists."""
    with server.connect() as connection:
        found = connection.execute('SELECT 1 FROM pg_database WHERE datname = %s', [database])
        if found.fetchone() is None:
            connection.execute(f'CREATE DATABASE {quote_identifier(database)}')


def check_collation(connection: psycopg.Connection[Any], collation: str) -> None:
    """Refuse a collation the connected database cannot give a text column.

    Parameters:
        connection: A connection to the database.
        collation: The collation's name.

    Raises:
        CopyError: If no collation of that name serves the database's encoding.
    """
    found = connection.execute(
        'SELECT 1 FROM pg_collation WHERE collname = %s AND collencoding IN '
        '(-1, (SELECT encoding FROM pg_database WHERE datname = current_database()))',
        [collation],
    ).fetchone()
    if found is None:
        raise CopyError(
            f'the server has no collation {collation!r} for this database; '
            'the catalog pg_collation lists those it has'
        )


def check_new_collation(connection: psycopg.Connection[Any], collation: str, schema: str) -> None:
    """Refuse to create a collation under a name the database already gives another.

    A second collation of the name, outside the copy's schema, would be the one a
    ``COLLATE`` clause naming it unqualified finds, so the copy's would not be the one
    a reader or a statement means. One in the copy's schema is a previous load's, and
    goes with the schema.

    Parameters:
        connection: A connection to the database.
        collation: The name of the collation to create.
        schema: The copy's schema.

    Raises:
        CopyError: If a collation of that name exists in another schema, naming it.
    """
    found = connection.execute(
        'SELECT n.nspname FROM pg_collation c JOIN pg_namespace n ON n.oid = c.collnamespace '
        'WHERE c.collname = %s AND n.nspname <> %s ORDER BY n.nspname',
        [collation, schema],
    ).fetchone()
    if found is not None:
        raise CopyError(
            f'the database has a collation {collation!r} already, in schema {found[0]}; the '
            'load creates the collation --icu-locale describes, so give it a name of its own '
            'with --text-collation'
        )


def create_collation(
    connection: psycopg.Connection[Any], schema: str, collation: Collation
) -> None:
    """Create a load's collation in the copy's schema, with ICU's validation made an error.

    PostgreSQL only warns of an ICU locale it cannot validate, and creates the collation
    regardless, unless ``icu_validation_level`` is ``error``; the statement runs with it
    set to ``error``, so that such a locale is refused.

    Parameters:
        connection: The load's connection, inside the transaction that creates the schema.
        schema: The copy's schema.
        collation: The collation to create.

    Raises:
        CopyError: If the server cannot create an ICU collation, as a server built
            without ICU cannot, or refuses the locale or the definition; naming why.
    """
    try:
        with connection.transaction():
            connection.execute("SET LOCAL icu_validation_level = 'error'")
            connection.execute(collation.create_statement(schema))
    except psycopg.errors.FeatureNotSupported as error:
        raise CopyError(
            f'the server cannot create ICU collation {collation.name!r}: it says {error!s}. '
            'A server built without ICU says so; pg_config --configure names --with-icu '
            'for one built with it'
        ) from error
    except psycopg.Error as error:
        raise CopyError(
            f'the server refused collation {collation.name!r} of ICU locale '
            f'{collation.icu_locale!r}: {error!s}'
        ) from error


def resolve_collation(
    connection: psycopg.Connection[Any], collation: Collation, schema: str
) -> None:
    """Refuse a collation the load does not create unless it resolves outside the copy's schema.

    The load reads the collation again once it has dropped and created the schema, so
    one that is not found, or is found in the copy's schema, would fail only after the
    copy is gone.

    Parameters:
        connection: A connection to the database, before the schema is touched.
        collation: The collation, which the load does not create.
        schema: The copy's schema.

    Raises:
        CopyError: If a ``COLLATE`` clause naming it finds no collation, or finds the
            one in the copy's schema.
    """
    try:
        found = read_collation(connection, collation.reference(schema))
    except psycopg.errors.UndefinedObject as error:
        raise CopyError(
            f'collation {collation.name!r} is not one a COLLATE clause finds in this database '
            f'(the search path does not reach it): {error!s}'
        ) from error
    if found['schema'] == schema:
        raise CopyError(
            f'collation {collation.name!r} is found in schema {schema}, the copy itself, '
            'which the load drops and creates again; give its ICU locale with --icu-locale, '
            'or name a collation outside the copy'
        )


def _wal_position(connection: psycopg.Connection[Any]) -> str:
    """Return the server's current WAL insert position."""
    row = connection.execute('SELECT pg_current_wal_insert_lsn()::text').fetchone()
    assert row is not None
    return str(row[0])


def _log_every_build(connection: psycopg.Connection[Any]) -> str:
    """Raise the session's ``wal_skip_threshold`` to its largest value; return the value.

    Under ``wal_level = minimal`` a relation created in a transaction is not logged as it
    is written; as the transaction commits, a relation smaller than the threshold is
    written to the WAL whole and a larger one is synced to disk instead.
    """
    row = connection.execute(
        "SELECT max_val, unit FROM pg_settings WHERE name = 'wal_skip_threshold'"
    ).fetchone()
    assert row is not None
    value = f'{row[0]}{row[1]}'
    connection.execute(f"SET wal_skip_threshold = '{value}'")
    return value


def _copy_rows(connection: psycopg.Connection[Any], schema: str, table: Table, path: Path) -> None:
    """Stream a row file into a table with ``COPY FROM STDIN``.

    Raises:
        CopyError: If the server took another number of rows than the dump wrote.
    """
    columns = ', '.join(quote_identifier(column.name) for column in table.columns)
    with connection.cursor() as cursor:
        with (
            cursor.copy(f'COPY {qualified(schema, table.name)} ({columns}) FROM STDIN') as copy,
            path.open('rb') as stream,
        ):
            while chunk := stream.read(COPY_CHUNK):
                copy.write(chunk)
        if cursor.rowcount != table.rows:
            raise CopyError(f'{table.name}: COPY took {cursor.rowcount} rows, not {table.rows}')


def load_postgresql(
    server: PostgresServer,
    directory: Path,
    definition: SchemaDefinition,
    profile: TextProfile,
    options: PostgresLoadOptions,
    *,
    before_change: Callable[[], None] | None = None,
) -> PostgresLoad:
    """Load a dump into PostgreSQL, timing every step on one connection.

    The schema takes the MySQL schema's name, in the probe's database (created when
    missing), and every text column the options' collation, or in the application
    layout the collation of its class, `APPLICATION_TEXT_COLLATION` being the one the
    load creates. The session's time zone is UTC throughout, and its
    ``standard_conforming_strings`` on. A collation the load does not create must be
    found, outside the copy's schema, by a ``COLLATE`` clause naming it
    (`resolve_collation`), and one it creates must not exist outside the copy's schema,
    before the schema is touched; one it creates is created in the transaction that
    drops and creates the schema, so that a collation the server refuses leaves the
    schema as it was. The collation's definition is then read from the catalog
    (`read_collation`) for the load's record. By default each table is created and
    filled in one transaction, so that with ``wal_level = minimal`` its rows are not
    written to the WAL, and each
    index, built in a transaction of its own, is not written to it either unless it is
    smaller than ``wal_skip_threshold`` (see `PostgresLoadOptions.logged_rows` for the
    form that writes everything). The layout (`benchmarks.brand_copy._pg_layout.copy_layout`)
    is settled before the server is reached, and with it the refusal of an integer value
    its type cannot hold (`benchmarks.brand_copy._pg_layout.integer_problems`) and, in the
    application layout, of a mult field's text value larger than ``mult.id``'s type
    holds (`ApplicationLayout.mult_id_types`); every
    ``c_upper`` and ``icu_level1`` value is checked once the rows are in
    (`benchmarks.brand_copy._layout.stored_text_problems`): a value outside ASCII, or a
    ``c_upper`` value ending in a space, fails the load before any index is built and
    leaves no completion record. Then,
    table by table in name order: the secondary and unique indexes, the ``upper()``
    twins the profile or the layout calls for, the
    foreign keys (added unchecked, then validated), the views, the identity restarts,
    and ``VACUUM (FREEZE, ANALYZE)``. Each index build is given the bytes and processes
    the import's rule gives MySQL's for that one key (`benchmarks.brand_copy._index_rule`),
    and is timed under the name of the MySQL key it comes from. The builds run with ``trace_sort`` on, so the workers each actually launched are
    counted from its messages (`launched_workers`). Last, the schema's comment is set to
    the load's completion record (`benchmarks.brand_copy._record`).

    Parameters:
        server: The owned PostgreSQL server, running.
        directory: The dump directory.
        definition: Its definition.
        profile: The text profile, which says which keys get an ``upper()`` twin.
        options: How to run the load.
        before_change: Called once every check has passed, just before the schema is
            dropped or created; None to call nothing.

    Returns:
        The load's record.

    Raises:
        CopyError: If the collation does not exist or is found only in the copy's schema,
            or exists and is to be created, or cannot be created; if the schema exists
            and ``options.replace`` is false; if a type, a key, a default or a view is
            not one the copy carries, an integer column holds a value its type cannot,
            or a mult field's text column one ``mult.id``'s type cannot, each found
            before the schema is touched; if a text value breaks the application layout,
            naming each column and how many values; or if a step fails.
    """
    started = time.perf_counter()
    database = options.database
    layout = options.layout
    mult_types = {} if layout is None else layout.mult_id_types()
    collation = options.text_collation if layout is None else APPLICATION_TEXT_COLLATION
    laid_out = copy_layout(
        definition,
        roles=None if layout is None else layout.search_roles(),
        profile=profile,
        text_collation=options.text_collation,
    )
    labels = index_labels(definition)
    too_large = integer_problems(definition, laid_out)
    if len(too_large) > 0:
        raise CopyError(
            'the layout gives each integer column the type of its declared width, and '
            'these hold values it cannot:\n' + '\n'.join(too_large)
        )
    fingerprint = dump_fingerprint(directory, definition)
    _ensure_database(server, database)
    load = PostgresLoad(database=database)
    timings = load.timings
    schema = definition.schema
    bounds = SortBounds.from_server(
        definition.index_build['innodb_ddl_buffer_size'],
        definition.index_build['innodb_buffer_pool_size'],
        definition.index_build['innodb_ddl_threads'],
    )
    workers = parallel_maintenance_workers(bounds.threads)
    with server.connect(database) as connection:
        connection.execute(UTC_TIME_ZONE)
        connection.execute(STANDARD_STRINGS)
        if collation.created:
            check_new_collation(connection, collation.name, schema)
        else:
            check_collation(connection, collation.name)
            resolve_collation(connection, collation, schema)
        found = connection.execute('SELECT 1 FROM pg_namespace WHERE nspname = %s', [schema])
        exists = found.fetchone() is not None
        if exists and not options.replace:
            raise CopyError(f'schema {schema!r} exists in {database}; pass --replace')
        saved = pending_saved_rows(connection, schema) if exists else None
        if saved is not None:
            raise CopyError(
                f'schema {saved} of database {database} holds the rows of schema {schema} '
                'that a web run saved and did not put back: put them back by running '
                f'`python -m benchmarks.bench_web --brand postgresql --database {database} --copy '
                f'{directory}` on '
                f'the copy, or, as the copy is to be replaced, discard them with '
                f'`DROP SCHEMA {quote_identifier(saved)} CASCADE`; then load again'
            )
        views = {view.name: view for view in laid_out.views}
        view_statements = [
            (view.name, view_statement(schema, views[view.name]))
            for view in views_in_order(definition.views)
        ]
        if before_change is not None:
            before_change()
        with connection.transaction():
            if exists:
                connection.execute(f'DROP SCHEMA {quote_identifier(schema)} CASCADE')
            wal = WalMeter.start(connection)
            connection.execute(f'CREATE SCHEMA {quote_identifier(schema)}')
            if collation.created:
                create_collation(connection, schema, collation)
        load.text_collation = read_collation(connection, collation.reference(schema))
        if layout is not None:
            load.collations = {
                ColumnClass.C_UPPER.value: read_collation(
                    connection, C_COLLATION.reference(schema)
                ),
                ColumnClass.ICU_LEVEL1.value: load.text_collation,
            }
        connection.execute(f'SET max_parallel_maintenance_workers = {workers}')
        if options.logged_rows:
            load.wal_skip_threshold = _log_every_build(connection)
        else:
            row = connection.execute('SHOW wal_skip_threshold').fetchone()
            load.wal_skip_threshold = '' if row is None else str(row[0])
        for table in definition.tables:
            path = rows_file(directory, table.name)
            # Created and filled in one transaction, the table's rows skip the WAL under
            # wal_level = minimal; committed first, they are logged as MySQL's are. The
            # rows' time runs to the commit, which syncs the rows that were not logged.
            with connection.transaction():
                with timings.timed(table.name, 'create'):
                    for statement in create_statements(
                        schema, laid_out.table(table.name), autovacuum=False
                    ):
                        connection.execute(statement)
                rows_started = time.perf_counter()
                if not options.logged_rows:
                    _copy_rows(connection, schema, table, path)
            if options.logged_rows:
                rows_started = time.perf_counter()
                with connection.transaction():
                    _copy_rows(connection, schema, table, path)
            timings.add(table.name, 'rows', time.perf_counter() - rows_started)
        wal.count('rows')
        if layout is not None:
            problems = stored_text_problems(connection, schema, definition, layout)
            if len(problems) > 0:
                raise CopyError(STORED_TEXT_FAILURE + '\n' + '\n'.join(problems))
        memory = None
        builds: list[tuple[Table, IndexLayout]] = [
            (table, index)
            for table in definition.tables
            for index in laid_out.table(table.name).indexes
        ]
        builds += [
            (table, twin)
            for table in definition.tables
            for twin in laid_out.table(table.name).upper_twins
        ]
        participation = connection.execute('SHOW parallel_leader_participation').fetchone()
        leader_participates = participation is not None and participation[0] == 'on'
        messages: list[str] = []
        connection.add_notice_handler(lambda notice: messages.append(notice.message_primary or ''))
        connection.execute('SET trace_sort = on')
        connection.execute("SET client_min_messages = 'log'")
        for table, index in builds:
            twin = index.twin_of is not None
            label = labels[index.name][0]
            sort_bytes = index_sort_bytes(
                table, [KeyPart(part.column, part.prefix) for part in index.parts]
            )
            buffer = ddl_buffer_size(bounds, sort_bytes)
            kilobytes = maintenance_work_mem_kb(buffer)
            if kilobytes != memory:
                connection.execute(f"SET maintenance_work_mem = '{kilobytes}kB'")
                memory = kilobytes
            step = f'upper_index.{label}' if twin else f'index.{label}'
            phase = 'upper_indexes' if twin else 'indexes'
            messages.clear()
            with timings.timed(table.name, phase, step):
                connection.execute(index_statement(schema, table.name, index))
            wal.count(phase)
            timings.index_settings[f'{table.name}.{step}'] = {
                'sort_estimate_bytes': sort_bytes,
                'maintenance_work_mem_kb': kilobytes,
                'max_parallel_maintenance_workers': workers,
                'workers_launched': launched_workers(
                    messages, leader_participates=leader_participates
                ),
            }
            if twin:
                load.upper_twins.append(f'{table.name}.{label}')
        connection.execute("SET client_min_messages = 'notice'")
        connection.execute('SET trace_sort = off')
        for table in definition.tables:
            foreign = foreign_keys_statement(schema, laid_out.table(table.name), validated=False)
            if foreign is not None:
                with timings.timed(table.name, 'foreign_keys'):
                    connection.execute(foreign)
        for table in definition.tables:
            for validation in validate_statements(schema, laid_out.table(table.name)):
                with timings.timed(table.name, 'foreign_key_validation'):
                    connection.execute(validation)
        wal.count('foreign_keys')
        for name, statement in view_statements:
            with timings.timed(name, 'views'):
                connection.execute(statement)
        wal.count('views')
        for table in definition.tables:
            restart = restart_statement(schema, laid_out.table(table.name), restart_value(table))
            if restart is not None:
                with timings.timed(table.name, 'sequences'):
                    connection.execute(restart)
        wal.count('sequences')
        for table in definition.tables:
            with timings.timed(table.name, 'settle'):
                connection.execute(f'VACUUM (FREEZE, ANALYZE) {qualified(schema, table.name)}')
            connection.execute(
                f'ALTER TABLE {qualified(schema, table.name)} RESET (autovacuum_enabled)'
            )
        wal.count('settle')
        load.wal_bytes = wal.total
        load.wal_phase_bytes = wal.phases
        facts: dict[str, Any] = {
            'profile': options.profile_digest,
            'rows_logged': options.logged_rows,
        }
        if layout is None:
            facts['text_collation'] = collation.name
            facts['text_collation_definition'] = load.text_collation
        else:
            facts.update(layout.to_record(), collations=load.collations, mult_id_types=mult_types)
        record = completion_record(fingerprint, **facts)
        connection.execute(
            f'COMMENT ON SCHEMA {quote_identifier(schema)} IS {quote_literal(record)}'
        )
    load.wall_seconds = time.perf_counter() - started
    return load


def pending_saved_rows(connection: psycopg.Connection[Any], schema: str) -> str | None:
    """Return the schema holding a web run's saved rows of a copy, while they wait to be put back.

    Parameters:
        connection: A connection to the copy's database.
        schema: The copy's schema.

    Returns:
        The saved schema (`SAVED_SUFFIX` after the copy's) when its `SAVED_MARK` table
        holds a row, so that the rows before the run are there alone; otherwise None.
    """
    saved = f'{schema}{SAVED_SUFFIX}'
    marked = connection.execute(
        'SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s',
        [saved, SAVED_MARK],
    ).fetchone()
    if marked is None:
        return None
    mark = f'{quote_identifier(saved)}.{quote_identifier(SAVED_MARK)}'
    row = connection.execute(f'SELECT COUNT(*) FROM {mark}').fetchone()  # nosec B608 - quoted identifiers
    return saved if row is not None and int(row[0]) > 0 else None


def read_postgres_completion(
    connection: psycopg.Connection[Any], schema: str
) -> dict[str, Any] | None:
    """Return the completion record a load left on a schema, or None.

    Parameters:
        connection: A connection to the copy's database.
        schema: The copy's schema.

    Returns:
        The record (`benchmarks.brand_copy._record.read_completion`), or None when the
        schema has none or does not exist.
    """
    row = connection.execute(
        "SELECT obj_description(oid, 'pg_namespace') FROM pg_namespace WHERE nspname = %s",
        [schema],
    ).fetchone()
    return read_completion(None if row is None else row[0])
