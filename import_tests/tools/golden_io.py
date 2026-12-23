"""The one serializer on both sides of every golden comparison.

`import_tests.tools.make_mini_goldens` writes a table through this module and the tests
read and compare through it, so the two agree on the format by construction rather than
by convention. It also holds the small amount of raw database access the suite needs,
over the driver of the brand the credentials name (`import_tests.tools.brand_sql`).

From an empty database the import is deterministic: row ids are handed out in table
order from the highest id already present. So a golden drops or reorders only what is
named here, each justified where it is applied.

Two of them are about values that are not stable: the columns the import stamps with
the wall clock (`WALL_CLOCK_COLUMNS`) are dropped, and one JSON list whose order pdsfile
documents as unstable (`_UNORDERED_JSON_COLUMNS`) is sorted. Any *other* column that differs between
two clean runs is a defect rather than a normalization candidate.

The third is about a value that is perfectly stable and simply redundant:
`DERIVED_COLUMNS` drops a column another column in the same row rebuilds. That is a size
decision rather than a stability one, and it is only safe because the rebuilding is
asserted -- `import_tests.test_goldens` re-derives each dropped column against the
database, so what is saved is bytes and not coverage.

The **mult-value mode** of `serialize_table` is the one used to compare two imports whose
mult ids may differ: several import processes writing one schema give a field's new values
ids in the order they arrive, so every mult column is written as the value its id names,
the ``mult`` table without its ids, ``mult_field`` without its counter, which leaves an
id unused where two importers met one value, and the rows of every table sorted, since a
key holding a mult id orders them by id. A value is written as the server's collation compares it,
because of two values the field's unique key merges, the one stored is the one met first.
No golden is written in that mode.

`without_surrogate_ids` is a fourth, and it is deliberately not part of writing or
reading a golden: only the re-import comparisons use it, because only a bundle deleted
and imported again is renumbered.
"""

from __future__ import annotations

import datetime
import functools
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from import_tests.tools import brand_sql
from opus_import import generations, import_util, list_junctions, mult_fields
from opus_support import collation_key

if TYPE_CHECKING:
    from collections.abc import Sequence

#: How a NULL is spelled, which is deliberately not the empty string: a column holding
#: an empty string and one holding NULL are different facts about the import.
NULL_TOKEN = '\\N'

#: The escapes that keep one row on one line and one value in one field. They are
#: applied in this order on the way out and reversed on the way in.
_ESCAPES = (('\\', '\\\\'), ('\t', '\\t'), ('\r', '\\r'), ('\n', '\\n'))

#: The columns the import stamps with the wall clock, which the goldens drop: when each
#: bundle's latest import began and ended. They differ between two identical runs by
#: design.
WALL_CLOCK_COLUMNS = {'import_bundle': frozenset({'started_at', 'finished_at'})}

#: The columns the mult-value mode also drops, which depend on how several importers
#: shared the work: which importer imported each bundle, and how many died holding it.
IMPORTER_COLUMNS = {'import_bundle': frozenset({'process_id', 'losses'})}

#: The extension every golden file carries.
GOLDEN_EXT = '.tsv'

#: The one column the goldens reorder before comparing, and the JSON list inside it.
#:
#: ``obs_preview.preview_images`` is ``PdsViewSet.to_dict()``, and pdsfile says in as many
#: words that its members come out "in the iteration order of a Python set, which is not
#: the order they were appended in and is not stable across processes". The set holds
#: objects, so the order does not follow the hash seed either: two identical imports store
#: the same images in a different order. Sorting the list makes the comparison about which
#: images an observation has rather than about which run wrote the row.
_UNORDERED_JSON_COLUMNS = {('obs_preview', 'preview_images'): 'viewables'}

#: What each entry of that list is sorted by.
_UNORDERED_JSON_SORT_KEY = 'url'

#: Tables the goldens deliberately do not cover, each with the reason it is excused.
#:
#: **Empty, and the empty state is the point.** This is not the same kind of exclusion as
#: the tables ``manage.py migrate`` creates, which the run measures for itself; these are
#: judgment calls, and none currently survives scrutiny. The table that most invites one
#: is ``definitions``, and it does not qualify: its rows are computed from the table
#: schemas rather than restating a checked-in file, and the UI reads it for every
#: tooltip, so a schema edit can change it silently.
#:
#: The mechanism stays because the rules it carries are what make an exclusion safe to
#: add. `import_tests.test_goldens` holds every entry to three: the table has to exist in
#: the run *and hold rows*, so an entry cannot outlive the table it excuses nor cover for
#: one that silently emptied; it has to be absent from the goldens directory, so an
#: excused table cannot also be compared; and it has to carry a reason. Those checks pass
#: trivially over an empty mapping and start doing work the moment anyone adds to it,
#: which is when they are needed. A table missing from the goldens for any other reason
#: still fails.
EXCLUDED_TABLES: dict[str, str] = {}

#: Columns a golden drops because another column in the same row rebuilds them.
#:
#: Dropping one is only safe because the rebuilding is asserted: ``DERIVATIONS`` in
#: `import_tests.test_goldens` re-derives each of these against the database, so a column
#: named here costs bytes and not coverage. Adding an entry without a derivation fails.
#:
#: ``obs_files.url`` is the whole list. It is ``holdings/`` or ``pds4-holdings/`` followed
#: by the logical path, on every row of the recorded fixture, and it is worth being
#: precise about whose behavior that is. pdsfile serves a file from ``html_root_`` + the
#: logical path, but ``html_root_`` *begins* with a slash, and OPUS strips it --
#: ``do_import_index`` stores ``file.url.strip('/')``. So the column is first-party
#: behavior over a third-party value, which is why the derivation is asserted rather than
#: assumed. The root also coincides with the regime only because the fixture preloads one
#: holdings directory per regime; pdsfile numbers them ``holdings1``, ``holdings2`` when
#: more than one is preloaded.
#:
#: It is dropped to save space: storing it would record a concatenation the assertion
#: reproduces for nothing.
#:
#: Nothing else in ``obs_files`` is a mechanical transform of the path. The four columns
#: whose names invite the suspicion were measured rather than assumed: some logical
#: paths carry two or more different values of ``sort_order``, ``short_name``,
#: ``full_name`` and ``product_order``, because one file serves several observations
#: under different product classifications. The rest are shelf-fed values, which have one
#: value per path in this fixture but are not computed from it.
DERIVED_COLUMNS = {'obs_files': frozenset({'url'})}

#: The columns numbered by the server or by the bundle registry rather than computed from
#: the holdings: ``id`` is a row id, ``obs_general_id`` names an observation's
#: ``obs_general`` row (a child table's primary key, or part of it), and
#: ``bundle_number`` is the registry's auto-incremented number. They are stable across two
#: clean runs from an empty database, which is why the goldens carry them, and they are
#: *not* stable across a bundle deleted and imported again: it is registered afresh, with
#: a new number and a range after every other, so its rows are renumbered.
#: `without_surrogate_ids` is what the re-import comparisons drop them with.
SURROGATE_ID_COLUMNS = frozenset({'id', 'obs_general_id', 'bundle_number'})

#: The column naming the bundle a row came from, where a table has one.
BUNDLE_COLUMN = 'bundle_id'

#: The column naming the observation a row belongs to, through which a table without
#: `BUNDLE_COLUMN` reaches its row's bundle in ``obs_general``.
OBSERVATION_COLUMN = 'obs_general_id'


def holds_observations(header: Sequence[str]) -> bool:
    """Return whether a table's rows belong to observations, and so to bundles.

    Parameters:
        header: The table's column names.

    Returns:
        True when it has `BUNDLE_COLUMN` or `OBSERVATION_COLUMN`: ``obs_general`` and
        every other observation table, and ``cart``.
    """
    return BUNDLE_COLUMN in header or OBSERVATION_COLUMN in header


@dataclass(frozen=True)
class DatabaseCredentials:
    """How to reach the database server a run imports into.

    Attributes:
        host: The server's host name. Use an address rather than ``localhost``: MySQLdb
            reads ``localhost`` as a request for a Unix socket, which exists on a
            developer's machine and not beside a CI service container. For PostgreSQL,
            libpq's host, which may be the directory of the server's socket.
        user: A user allowed to create and drop schemas, because each run creates its
            own.
        password: That user's password.
        brand: The server's brand, ``MySQL`` or ``PostgreSQL``, as
            `opus_import.importdb.get_db` reads it. The suite's import runs and its own
            statements (`import_tests.tools.brand_sql`) go to that brand.
        database: The database a PostgreSQL connection opens, in which a run creates its
            schemas; MySQL has none.
    """

    host: str
    user: str
    password: str
    brand: str = 'MySQL'
    database: str = ''


def connect(credentials: DatabaseCredentials, schema: str | None) -> Any:
    """Open a connection to the server, optionally selecting a schema.

    Parameters:
        credentials: How to reach the server.
        schema: The schema to select, or None to connect without one -- which is what
            creating or dropping a database needs.

    Returns:
        The open connection (`import_tests.tools.brand_sql.connect`). The caller closes
        it. The return type is deliberately untyped: the drivers' stubs annotate neither
        ``cursor()`` nor the connection methods, so a precise type here would only move
        the same suppression to every call site.
    """
    return brand_sql.connect(credentials, schema)


def execute(
    credentials: DatabaseCredentials,
    schema: str | None,
    statement: str,
    parameters: Sequence[Any] = (),
) -> None:
    """Run one statement that returns no rows.

    Parameters:
        credentials: How to reach the server.
        schema: The schema to run it in, or None.
        statement: The SQL to run, its identifiers quoted as MySQL quotes them
            (`import_tests.tools.brand_sql.requoted`).
        parameters: The values to bind; with none, the statement is sent as written.
    """
    connection = connect(credentials, schema)
    try:
        cursor = connection.cursor()
        cursor.execute(
            brand_sql.requoted(credentials, statement), parameters if parameters else None
        )
        connection.commit()
    finally:
        connection.close()


def query(
    credentials: DatabaseCredentials,
    schema: str | None,
    statement: str,
    parameters: Sequence[Any] = (),
) -> list[tuple[Any, ...]]:
    """Run one query and return every row.

    Parameters:
        credentials: How to reach the server.
        schema: The schema to run it in, or None.
        statement: The SQL to run, its identifiers quoted as MySQL quotes them
            (`import_tests.tools.brand_sql.requoted`).
        parameters: The values to bind.

    Returns:
        The rows, as the driver returned them; none for a statement that returns no
        rows.
    """
    connection = connect(credentials, schema)
    try:
        cursor = connection.cursor()
        cursor.execute(brand_sql.requoted(credentials, statement), parameters)
        return [] if cursor.description is None else list(cursor.fetchall())
    finally:
        connection.close()


def list_tables(credentials: DatabaseCredentials, schema: str) -> list[str]:
    """Return every base table a schema holds, sorted, under the names the import uses.

    A view is not listed (`list_views` lists them). ``obs_general_rows``, the base table
    the ``obs_general`` view shows the served generation of, is listed as ``obs_general``
    (`opus_import.generations.logical_table_name`), as the import names it; every function
    here that reads a table by name reads that base table for ``obs_general``, so its
    golden holds every generation's rows and the generation columns.

    Parameters:
        credentials: How to reach the server.
        schema: The schema to list.

    Returns:
        The table names. An absent schema lists nothing rather than raising, which is
        what makes a before/after diff around a step that creates the schema work.
    """
    rows = query(
        credentials,
        None,
        'SELECT TABLE_NAME FROM information_schema.TABLES '
        "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'",
        [schema],
    )
    return sorted(generations.logical_table_name(str(row[0])) for row in rows)


def list_views(credentials: DatabaseCredentials, schema: str) -> list[str]:
    """Return every view a schema holds, sorted.

    Parameters:
        credentials: How to reach the server.
        schema: The schema to list.

    Returns:
        The view names; none for an absent schema.
    """
    rows = query(
        credentials,
        None,
        'SELECT TABLE_NAME FROM information_schema.VIEWS WHERE TABLE_SCHEMA = %s',
        [schema],
    )
    return sorted(str(row[0]) for row in rows)


def table_columns(
    credentials: DatabaseCredentials, schema: str, table: str
) -> list[tuple[str, str]]:
    """Return a table's columns in declaration order, with their data types.

    Parameters:
        credentials: How to reach the server.
        schema: The schema.
        table: The table.

    Returns:
        (column name, MySQL data type) pairs.
    """
    rows = query(
        credentials,
        None,
        'SELECT COLUMN_NAME, DATA_TYPE FROM information_schema.COLUMNS '
        'WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION',
        [schema, generations.physical_table_name(table)],
    )
    return [(str(row[0]), str(row[1])) for row in rows]


def _primary_key(credentials: DatabaseCredentials, schema: str, table: str) -> list[str]:
    """Return a table's primary key columns, in key order.

    Parameters:
        credentials: How to reach the server.
        schema: The schema.
        table: The table.

    Returns:
        The column names, or an empty list for a table with no primary key.
    """
    rows = query(
        credentials,
        None,
        brand_sql.primary_key_query(credentials),
        brand_sql.primary_key_parameters(
            credentials, schema, generations.physical_table_name(table)
        ),
    )
    return [str(row[0]) for row in rows]


def encode_value(value: Any) -> str:
    """Render one database value as a golden field.

    Parameters:
        value: The value MySQLdb returned.

    Returns:
        `NULL_TOKEN` for NULL, the ISO form of a date or time, a hexadecimal literal for
        binary data, and the value's own text otherwise, with tabs, newlines and
        backslashes escaped so one row stays on one line.
    """
    if value is None:
        return NULL_TOKEN
    if isinstance(value, (bytes, bytearray)):
        return '0x' + bytes(value).hex()
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        text = value.isoformat()
    else:
        # Everything else -- integers, floats, decimals, intervals -- renders through
        # str(), which round-trips a float to its shortest exact form and keeps a
        # decimal's scale.
        text = str(value)
    for raw, escaped in _ESCAPES:
        text = text.replace(raw, escaped)
    return text


#: The table holding every mult field's values, and the one naming the fields.
_MULT_TABLE = 'mult'
_MULT_FIELD_TABLE = 'mult_field'


#: The columns outside the observation tables that hold a mult id: a surface geometry
#: category's body in ``table_names``, an id of the selector's field.
_OTHER_MULT_COLUMNS = {
    'table_names': {'target_name': ('obs_surface_geometry_name.target_name', False)},
}


@functools.cache
def _mult_columns() -> dict[str, dict[str, tuple[str, bool]]]:
    """Return every column of a packaged observation schema that holds mult ids, and the
    `_OTHER_MULT_COLUMNS`.

    Returns:
        For each table, each such column's field (its qualified name) and whether the
        column holds a JSON list of ids rather than one. A ``mult_list`` column's junction
        table holds one id of the column's field in each row.
    """
    columns: dict[str, dict[str, tuple[str, bool]]] = {
        table: dict(table_columns) for table, table_columns in _OTHER_MULT_COLUMNS.items()
    }
    for schema_file in import_util.table_schema_files('obs_*.json'):
        table = schema_file.name.removesuffix('.json')
        for entry in json.loads(schema_file.read_text(encoding='utf-8')):
            if mult_fields.is_mult_column(entry):
                name = import_util.mult_field_name(table, entry['field_name'], entry)
                is_list = entry['field_type'] == list_junctions.LIST_FIELD_TYPE
                columns.setdefault(table, {})[entry['field_name']] = (name, is_list)
                if is_list:
                    junction = list_junctions.junction_table(table, entry['field_name'])
                    columns[junction] = {list_junctions.JUNCTION_MULT_COLUMN: (name, False)}
    return columns


def _mult_values(credentials: DatabaseCredentials, schema: str) -> dict[tuple[str, int], str]:
    """Return every mult value a schema holds, keyed by its field's name and its id.

    Each value is given as the server's collation compares it
    (`opus_support.collation_key`): the unique key on ``(field_id, value)`` merges values
    that differ only in case or accent, and which spelling the merged row keeps is the
    first one met, which with several importers is the order they met them in.
    """
    mult, mult_field = (brand_sql.quote(credentials, t) for t in (_MULT_TABLE, _MULT_FIELD_TABLE))
    rows = query(
        credentials,
        schema,
        f'SELECT f.qualified_name, m.id, m.value FROM {mult} m '  # nosec B608
        f'JOIN {mult_field} f ON f.field_id = m.field_id',
    )
    return {(str(name), int(mult_id)): collation_key(str(value)) for name, mult_id, value in rows}


def _as_mult_value(values: dict[tuple[str, int], str], field: tuple[str, bool], stored: Any) -> Any:
    """Return a mult column's stored id, or JSON list of ids, as the values they name.

    Parameters:
        values: What `_mult_values` returned.
        field: The column's field and whether it holds a list.
        stored: The column's value: an id, an id as text, a JSON list of ids, or NULL.

    Returns:
        The value, or the JSON list of values; NULL stays NULL.
    """
    name, is_list = field
    if stored is None:
        return None
    if is_list:
        return json.dumps([values[(name, int(mult_id))] for mult_id in json.loads(stored)])
    return values[(name, int(stored))]


#: The table whose ``trigger_val`` holds an id of the mult field its row's
#: ``trigger_tab`` and ``trigger_col`` name, so which field a value belongs to varies by row.
_TRIGGER_TABLE = 'partables'


def _with_trigger_value(
    values: dict[tuple[str, int], str], columns: Sequence[str], row: Sequence[Any]
) -> tuple[Any, ...]:
    """Return a ``partables`` row with its ``trigger_val`` given as the value its id names.

    Parameters:
        values: What `_mult_values` returned.
        columns: The row's column names, in order.
        row: The row as read.

    Returns:
        The row, its ``trigger_val`` replaced by the mult value of the field
        ``<trigger_tab>.<trigger_col>``.
    """
    fields = dict(zip(columns, row, strict=True))
    field = (f'{fields["trigger_tab"]}.{fields["trigger_col"]}', False)
    fields['trigger_val'] = _as_mult_value(values, field, fields['trigger_val'])
    return tuple(fields[column] for column in columns)


def serialize_table(
    credentials: DatabaseCredentials, schema: str, table: str, *, mult_values: bool = False
) -> str:
    """Read one table and render it as its golden text.

    `WALL_CLOCK_COLUMNS` names the columns the import stamps with the clock, which are
    dropped. `DERIVED_COLUMNS` names the further columns dropped
    because the same value is derivable from another column beside it, and one column is
    reordered rather than dropped -- see `_UNORDERED_JSON_COLUMNS`. Nothing else is
    normalized: from an empty database every other value the import writes is the same on
    every run, and one that is not is a defect rather than a normalization candidate.

    Both the generator and the comparison call this, so a golden and the run it is
    compared against are projected the same way by construction rather than by two lists
    agreeing.

    Parameters:
        credentials: How to reach the server.
        schema: The schema to read.
        table: The table to read.
        mult_values: True for the mult-value mode: every mult column holds the value its
            id names (``partables``' ``trigger_val`` among them), ``mult`` is written
            without its ``id`` and ``mult_field`` without its ``last_id``,
            `IMPORTER_COLUMNS` are dropped, every value of a mult field is written as its
            `opus_support.collation_key`, and the rows are sorted.

    Returns:
        A header line of column names, then one line per row, ordered by primary key, or
        sorted in the mult-value mode.
    """
    dropped = DERIVED_COLUMNS.get(table, frozenset()) | WALL_CLOCK_COLUMNS.get(table, frozenset())
    if mult_values:
        dropped |= IMPORTER_COLUMNS.get(table, frozenset())
    if mult_values and table == _MULT_TABLE:
        dropped |= {'id'}
    if mult_values and table == _MULT_FIELD_TABLE:
        # The counter counts ids taken, and an id taken for a value another importer
        # stored first, or by an importer that died, is left unused, so it depends on
        # how the importers met.
        dropped |= {'last_id'}
    columns = [name for name, _ in table_columns(credentials, schema, table) if name not in dropped]
    if len(columns) == 0:
        return '\n'
    key = _primary_key(credentials, schema, table)
    order_by = key if len(key) > 0 else columns
    q = functools.partial(brand_sql.quote, credentials)
    quoted = ', '.join(q(name) for name in columns)
    ordering = ', '.join(q(name) for name in order_by)
    physical = q(generations.physical_table_name(table))
    rows = query(credentials, schema, f'SELECT {quoted} FROM {physical} ORDER BY {ordering}')
    mult_columns = _mult_columns().get(table, {}) if mult_values else {}
    values = (
        _mult_values(credentials, schema)
        if mult_columns or (mult_values and table == _TRIGGER_TABLE)
        else {}
    )
    if mult_values and table == _TRIGGER_TABLE:
        rows = [_with_trigger_value(values, columns, row) for row in rows]

    def field_text(column: str, value: Any) -> str:
        """Return one field as the golden writes it."""
        if column in mult_columns:
            value = _as_mult_value(values, mult_columns[column], value)
        elif mult_values and table == _MULT_TABLE and column == 'value':
            value = collation_key(str(value))
        return encode_value(_ordered(table, column, value))

    lines = [
        '\t'.join(field_text(column, value) for column, value in zip(columns, row, strict=True))
        for row in rows
    ]
    if mult_values:
        # A key holding a mult id orders rows by id, which the mode leaves out.
        lines.sort()
    return '\n'.join(['\t'.join(columns), *lines]) + '\n'


def serialize_stored_table(credentials: DatabaseCredentials, schema: str, table: str) -> str:
    """Read one table whole, as it is stored: no column dropped, masked or reordered.

    This is what a check that something left a schema as it was compares. The golden text
    (`serialize_table`) leaves out `WALL_CLOCK_COLUMNS` and `DERIVED_COLUMNS`, so a change
    to those alone does not show in it.

    Parameters:
        credentials: How to reach the server.
        schema: The schema to read.
        table: The table to read.

    Returns:
        A header line of every column, then one line per row in `encode_value` form, the
        lines sorted.
    """
    columns = [name for name, _ in table_columns(credentials, schema, table)]
    if len(columns) == 0:
        return '\n'
    q = functools.partial(brand_sql.quote, credentials)
    quoted = ', '.join(q(name) for name in columns)
    physical = q(generations.physical_table_name(table))
    rows = query(credentials, schema, f'SELECT {quoted} FROM {physical}')
    lines = sorted('\t'.join(encode_value(value) for value in row) for row in rows)
    return '\n'.join(['\t'.join(columns), *lines]) + '\n'


def without_surrogate_ids(text: str) -> str:
    """Return a serialized table with the server-numbered columns dropped and rows sorted.

    Both go together: dropping the ids without sorting would still compare unequal,
    because the rows are serialized in primary-key order and a renumbered bundle's rows
    move to the end of it. What survives is the question this normalization exists to
    ask -- does the table hold the same rows, with the same values, as before -- and what
    it gives up is where in the id sequence those rows sit.

    Parameters:
        text: A `serialize_table` result, or a golden written from one.

    Returns:
        The same text with every `SURROGATE_ID_COLUMNS` field removed from the header and
        from every row, and the rows sorted. Text with no lines at all comes back
        unchanged: a golden is written with a header line and a serialized table always
        has one, so an empty one is a corrupted file, and returning it lets the
        comparison fail as a readable difference rather than as a traceback here.
    """
    lines = text.splitlines()
    if len(lines) == 0:
        return text
    header = lines[0].split('\t')
    keep = [index for index, name in enumerate(header) if name not in SURROGATE_ID_COLUMNS]

    def project(line: str) -> str:
        """Return one line with the surrogate id fields removed.

        Parameters:
            line: A header or row line.

        Returns:
            The line's remaining fields, tab-separated.
        """
        fields = line.split('\t')
        return '\t'.join(fields[index] for index in keep)

    return '\n'.join([project(lines[0]), *sorted(project(line) for line in lines[1:])]) + '\n'


def tables_holding_bundle(
    credentials: DatabaseCredentials, schema: str, tables: Sequence[str], bundle: str
) -> set[str]:
    """Return which of those tables carry rows belonging to one bundle.

    A table with `BUNDLE_COLUMN` is asked by it, and one with only `OBSERVATION_COLUMN`
    by joining ``obs_general``'s base table through it, so every generation's rows are
    asked about, as they are in ``obs_general`` itself. A table with neither carries none:
    that is every mult table, and every table the dictionary and finalization steps write.

    Parameters:
        credentials: How to reach the server.
        schema: The schema to look in.
        tables: The tables to ask about.
        bundle: The bundle id.

    Returns:
        The names of the tables holding at least one of that bundle's rows.
    """
    holding = set()
    q = functools.partial(brand_sql.quote, credentials)
    bundle_column, general = q(BUNDLE_COLUMN), q(generations.physical_table_name('obs_general'))
    for table in tables:
        names = [name for name, _type in table_columns(credentials, schema, table)]
        if BUNDLE_COLUMN in names:
            statement = (
                f'SELECT 1 FROM {q(generations.physical_table_name(table))} '  # nosec B608
                f'WHERE {bundle_column} = %s LIMIT 1'
            )
        elif OBSERVATION_COLUMN in names:
            statement = (
                f'SELECT 1 FROM {q(table)} t '  # nosec B608
                f'JOIN {general} g '
                f'ON g.{q("id")} = t.{q(OBSERVATION_COLUMN)} WHERE g.{bundle_column} = %s LIMIT 1'
            )
        else:
            continue
        rows = query(credentials, schema, statement, [bundle])
        if len(rows) > 0:
            holding.add(table)
    return holding


def _ordered(table: str, column: str, value: Any) -> Any:
    """Return a value with the one unordered JSON list this suite knows about sorted.

    Parameters:
        table: The table the value came from.
        column: The column it came from.
        value: The value.

    Returns:
        The value unchanged, unless it is a column `_UNORDERED_JSON_COLUMNS` names, in
        which case its JSON list is re-encoded in sorted order.
    """
    list_key = _UNORDERED_JSON_COLUMNS.get((table, column))
    if list_key is None or not isinstance(value, str):
        return value
    decoded = json.loads(value)
    decoded[list_key] = sorted(
        decoded[list_key], key=lambda entry: str(entry.get(_UNORDERED_JSON_SORT_KEY, ''))
    )
    return json.dumps(decoded)


def golden_path(directory: Path, table: str) -> Path:
    """Return where one table's golden file lives.

    Parameters:
        directory: The goldens directory.
        table: The table name.

    Returns:
        The file path.
    """
    return directory / f'{table}{GOLDEN_EXT}'


def write_golden(directory: Path, table: str, text: str) -> Path:
    """Write one table's golden file.

    Parameters:
        directory: The goldens directory. It is created.
        table: The table name.
        text: The serialized table.

    Returns:
        The file written.
    """
    directory.mkdir(parents=True, exist_ok=True)
    target = golden_path(directory, table)
    target.write_text(text, encoding='utf-8')
    return target


def read_golden(directory: Path, table: str) -> str:
    """Read one table's golden file.

    Parameters:
        directory: The goldens directory.
        table: The table name.

    Returns:
        The file's text.
    """
    return golden_path(directory, table).read_text(encoding='utf-8')


def goldened_tables(directory: Path) -> list[str]:
    """Return every table the goldens cover, sorted.

    Parameters:
        directory: The goldens directory.

    Returns:
        The table names.
    """
    if not directory.is_dir():
        return []
    return sorted(path.stem for path in directory.glob(f'*{GOLDEN_EXT}'))


def tables_to_golden(
    credentials: DatabaseCredentials, schema: str, django_tables: frozenset[str]
) -> list[str]:
    """Return the tables a run leaves behind that the goldens are expected to cover.

    The rule in one place, because the generator writing the goldens and the test
    comparing them have to mean the same thing by it: everything the schema holds, minus
    the tables ``manage.py migrate`` created -- which the run measures for itself -- minus
    `EXCLUDED_TABLES`, which are written down with their reasons.

    Parameters:
        credentials: How to reach the server.
        schema: The schema the run imported into.
        django_tables: The tables the migration created.

    Returns:
        The table names, sorted.
    """
    return sorted(
        table
        for table in list_tables(credentials, schema)
        if table not in django_tables and table not in EXCLUDED_TABLES
    )
