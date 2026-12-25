"""A MySQL schema's definition as the copy records it, and how it is read from the server."""

from __future__ import annotations

import graphlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from benchmarks.bench_server import query, quote_identifier

if TYPE_CHECKING:
    from pathlib import Path


class CopyError(Exception):
    """Raised when a schema, a value or a server state is one the copy cannot carry exactly."""


#: The version of the definition file's layout.
DEFINITION_FORMAT = 1

#: The definition file in a dump directory.
DEFINITION_FILE = 'definition.json'

#: The directory of row files in a dump directory.
ROWS_DIR = 'rows'

#: The row files' suffix.
ROWS_SUFFIX = '.tsv'

#: The MySQL ``DATA_TYPE`` values of each kind of value the copy carries. A column of any
#: other type is refused by name. A ``timestamp`` is a ``datetime`` once the session's
#: time zone is UTC (`UTC_SESSION`): both are then read and written as their UTC value.
INTEGER_TYPES = frozenset({'tinyint', 'smallint', 'mediumint', 'int', 'bigint'})
TEXT_TYPES = frozenset({'char', 'varchar', 'tinytext', 'text', 'mediumtext', 'longtext'})
BINARY_TYPES = frozenset({'binary', 'varbinary', 'tinyblob', 'blob', 'mediumblob', 'longblob'})
_KIND_OF_TYPE: dict[str, str] = {
    **dict.fromkeys(INTEGER_TYPES, 'integer'),
    **dict.fromkeys(TEXT_TYPES, 'text'),
    **dict.fromkeys(BINARY_TYPES, 'binary'),
    'float': 'float',
    'double': 'double',
    'decimal': 'decimal',
    'enum': 'enum',
    'datetime': 'datetime',
    'timestamp': 'datetime',
    'date': 'date',
    'json': 'json',
}

#: The statement that makes a MySQL session read and write every ``timestamp`` as its UTC
#: value. A ``datetime`` is stored without a zone and is read and written as stored, which
#: the web application writes in UTC; every connection that reads or writes the copy's
#: values runs it first, so that a ``timestamp`` is UTC too.
UTC_SESSION = "SET SESSION time_zone = '+00:00'"

#: What a table, view or key name may not hold: the load's timings and sizes are recorded
#: under metric names that join those names with it (`benchmarks.brand_copy._timings`).
NAME_SEPARATOR = '.'

#: An ``enum`` member in ``COLUMN_TYPE``: single-quoted, a quote inside doubled.
_ENUM_MEMBER = re.compile(r"'((?:[^']|'')*)'")

#: A ``decimal`` type's precision and scale in ``COLUMN_TYPE``.
_DECIMAL_TYPE = re.compile(r'decimal\((\d+),(\d+)\)')


@dataclass(frozen=True)
class Column:
    """One column of a table or view, as ``information_schema.COLUMNS`` describes it.

    Attributes:
        name: The column's name.
        column_type: MySQL's full type, such as ``int unsigned`` or ``varchar(240)``.
        data_type: MySQL's type name alone, such as ``int``.
        nullable: Whether it may hold NULL.
        default: Its default as ``COLUMN_DEFAULT`` prints it, or None for none (or NULL).
        default_is_expression: Whether the default is an expression rather than a value.
        auto_increment: Whether it is the table's ``AUTO_INCREMENT`` column.
        charset: Its character set, for a text column.
        collation: Its collation, for a text column.
        length: Its most characters (text) or bytes (binary), where the type has one.
        datetime_precision: Its fractional-second digits, for a ``datetime`` or a
            ``timestamp``.
        enum_values: An ``enum``'s members, in declaration order.
        generated: Whether its value is computed from other columns.
    """

    name: str
    column_type: str
    data_type: str
    nullable: bool
    default: str | None = None
    default_is_expression: bool = False
    auto_increment: bool = False
    charset: str | None = None
    collation: str | None = None
    length: int | None = None
    datetime_precision: int | None = None
    enum_values: tuple[str, ...] = ()
    generated: bool = False

    @property
    def unsigned(self) -> bool:
        """Whether it is an unsigned integer column."""
        return self.data_type in INTEGER_TYPES and 'unsigned' in self.column_type.split()

    @property
    def kind(self) -> str:
        """The kind of value it holds, which decides how a value is written and compared.

        Returns:
            One of ``integer``, ``float``, ``double``, ``decimal``, ``text``, ``enum``,
            ``binary``, ``datetime``, ``date`` and ``json``.

        Raises:
            CopyError: For a type the copy does not carry.
        """
        if self.data_type not in _KIND_OF_TYPE:
            raise CopyError(
                f'column {self.name!r} has type {self.column_type}, which no rule copies'
            )
        return _KIND_OF_TYPE[self.data_type]

    @property
    def decimal_digits(self) -> tuple[int, int]:
        """A ``decimal`` column's precision and scale.

        Raises:
            CopyError: If the type does not state them.
        """
        match = _DECIMAL_TYPE.fullmatch(self.column_type.split()[0])
        if match is None:
            raise CopyError(f'column {self.name!r}: cannot read the digits of {self.column_type}')
        return int(match[1]), int(match[2])


@dataclass(frozen=True)
class KeyPart:
    """One column of a key.

    Attributes:
        column: The column.
        prefix: How many leading characters (or bytes) are indexed, or None for all.
        descending: Whether the part is stored in descending order.
    """

    column: str
    prefix: int | None = None
    descending: bool = False


@dataclass(frozen=True)
class Key:
    """A secondary or unique key.

    Attributes:
        name: Its MySQL name, unique within its table.
        unique: Whether it is a unique key.
        parts: Its columns, in key order.
    """

    name: str
    unique: bool
    parts: tuple[KeyPart, ...]


@dataclass(frozen=True)
class ForeignKey:
    """A foreign key.

    Attributes:
        name: Its constraint name.
        columns: The referencing columns, in order.
        referenced_table: The table referred to, in the same schema.
        referenced_columns: The columns referred to, in order.
        on_update: The ``ON UPDATE`` rule, such as ``CASCADE``.
        on_delete: The ``ON DELETE`` rule.
    """

    name: str
    columns: tuple[str, ...]
    referenced_table: str
    referenced_columns: tuple[str, ...]
    on_update: str
    on_delete: str


@dataclass(frozen=True)
class Table:
    """A base table: its columns, keys and rows as the dump found them.

    Attributes:
        name: The table's name.
        columns: Its columns, in order.
        primary_key: Its primary key's columns, in key order.
        keys: Its secondary and unique keys, in name order.
        foreign_keys: Its foreign keys, in name order.
        auto_increment: The next ``AUTO_INCREMENT`` value, for a table with such a column.
        create_statement: ``SHOW CREATE TABLE``'s statement.
        rows: How many rows the dump wrote.
        integer_maxima: The largest stored value of each integer column, or None for a
            column holding no value.
    """

    name: str
    columns: tuple[Column, ...]
    primary_key: tuple[str, ...]
    keys: tuple[Key, ...]
    foreign_keys: tuple[ForeignKey, ...]
    auto_increment: int | None
    create_statement: str
    rows: int = 0
    integer_maxima: dict[str, int | None] = field(default_factory=dict)

    def column(self, name: str) -> Column:
        """Return a column by its name.

        Parameters:
            name: The column's name, in any case, as MySQL matches it.

        Returns:
            The column.

        Raises:
            CopyError: If the table has no such column.
        """
        for column in self.columns:
            if column.name.lower() == name.lower():
                return column
        raise CopyError(f'table {self.name!r} has no column {name!r}')


@dataclass(frozen=True)
class View:
    """A view.

    Attributes:
        name: The view's name.
        columns: Its columns, as ``information_schema.COLUMNS`` describes them.
        select: Its ``SELECT``, as ``information_schema.VIEWS`` prints it.
        security_invoker: Whether it runs with the invoker's privileges.
        create_statement: ``SHOW CREATE VIEW``'s statement.
        reads: The tables and views of the schema it reads.
    """

    name: str
    columns: tuple[Column, ...]
    select: str
    security_invoker: bool
    create_statement: str
    reads: tuple[str, ...]


@dataclass(frozen=True)
class SchemaDefinition:
    """Everything the copy recorded about a schema.

    Attributes:
        schema: The MySQL schema's name.
        charset: Its default character set.
        collation: Its default collation.
        server_version: The MySQL server's version.
        tables: Its base tables, in name order.
        views: Its views, in name order.
        index_build: The server's `INDEX_BUILD_VARIABLES`, from which both loads size
            their index builds.
    """

    schema: str
    charset: str
    collation: str
    server_version: str
    tables: tuple[Table, ...]
    views: tuple[View, ...]
    index_build: dict[str, int] = field(default_factory=dict)

    def table(self, name: str) -> Table:
        """Return a table by its exact name.

        Parameters:
            name: The table's name.

        Returns:
            The table.

        Raises:
            CopyError: If there is no such table.
        """
        for table in self.tables:
            if table.name == name:
                return table
        raise CopyError(f'schema {self.schema!r} has no table {name!r}')

    def to_json(self) -> str:
        """Write the definition as JSON.

        Returns:
            The JSON text, with the layout version.
        """
        content = asdict(self)
        content['format'] = DEFINITION_FORMAT
        return json.dumps(content, indent=1, sort_keys=True) + '\n'

    @classmethod
    def from_json(cls, text: str) -> SchemaDefinition:
        """Read a definition from its JSON form.

        Parameters:
            text: The JSON text `to_json` wrote.

        Returns:
            The definition.

        Raises:
            CopyError: If the text is not a JSON object, the layout version is not the one
                this module writes, or a name holds `NAME_SEPARATOR`
                (`require_separable_names`).
        """
        try:
            content = json.loads(text)
        except json.JSONDecodeError as error:
            raise CopyError(f'the definition is not JSON: {error}') from error
        if not isinstance(content, dict):
            raise CopyError(f'the definition is a JSON {type(content).__name__}, not an object')
        if content.get('format') != DEFINITION_FORMAT:
            raise CopyError(
                f'definition format {content.get("format")!r} is not {DEFINITION_FORMAT}'
            )
        definition = cls(
            schema=content['schema'],
            charset=content['charset'],
            collation=content['collation'],
            server_version=content['server_version'],
            tables=tuple(_table_from_json(entry) for entry in content['tables']),
            views=tuple(_view_from_json(entry) for entry in content['views']),
            index_build=dict(content['index_build']),
        )
        require_separable_names(definition)
        return definition

    @classmethod
    def load(cls, directory: Path) -> SchemaDefinition:
        """Read the definition of a dump directory.

        Parameters:
            directory: The dump directory.

        Returns:
            The definition.

        Raises:
            CopyError: If the directory has no definition file, or as `from_json` raises.
        """
        path = directory / DEFINITION_FILE
        if not path.is_file():
            raise CopyError(f'{path} does not exist: {directory} holds no dump')
        return cls.from_json(path.read_text(encoding='utf-8'))


def views_in_order(views: tuple[View, ...]) -> list[View]:
    """Order views so that each comes after the views of the same schema it reads.

    Parameters:
        views: The views.

    Returns:
        The views; those reading none of each other in name order.
    """
    by_name = {view.name: view for view in views}
    order = graphlib.TopologicalSorter(
        {view.name: {name for name in view.reads if name in by_name} for view in views}
    )
    order.prepare()
    ordered: list[View] = []
    while order.is_active():
        ready = sorted(order.get_ready())
        ordered.extend(by_name[name] for name in ready)
        order.done(*ready)
    return ordered


def _column_from_json(entry: dict[str, Any]) -> Column:
    """Rebuild a column from its JSON form."""
    return Column(**{**entry, 'enum_values': tuple(entry['enum_values'])})


def _table_from_json(entry: dict[str, Any]) -> Table:
    """Rebuild a table from its JSON form."""
    return Table(
        name=entry['name'],
        columns=tuple(_column_from_json(column) for column in entry['columns']),
        primary_key=tuple(entry['primary_key']),
        keys=tuple(
            Key(
                name=key['name'],
                unique=key['unique'],
                parts=tuple(KeyPart(**part) for part in key['parts']),
            )
            for key in entry['keys']
        ),
        foreign_keys=tuple(
            ForeignKey(
                name=fk['name'],
                columns=tuple(fk['columns']),
                referenced_table=fk['referenced_table'],
                referenced_columns=tuple(fk['referenced_columns']),
                on_update=fk['on_update'],
                on_delete=fk['on_delete'],
            )
            for fk in entry['foreign_keys']
        ),
        auto_increment=entry['auto_increment'],
        create_statement=entry['create_statement'],
        rows=entry['rows'],
        integer_maxima=dict(entry['integer_maxima']),
    )


def _view_from_json(entry: dict[str, Any]) -> View:
    """Rebuild a view from its JSON form."""
    return View(
        name=entry['name'],
        columns=tuple(_column_from_json(column) for column in entry['columns']),
        select=entry['select'],
        security_invoker=entry['security_invoker'],
        create_statement=entry['create_statement'],
        reads=tuple(entry['reads']),
    )


def enum_members(column_type: str) -> tuple[str, ...]:
    """Read an ``enum`` type's members.

    Parameters:
        column_type: ``COLUMN_TYPE``, such as ``enum('Y','N')``.

    Returns:
        The members in declaration order, each doubled quote undone.
    """
    return tuple(member.replace("''", "'") for member in _ENUM_MEMBER.findall(column_type))


def _text(value: Any) -> str:
    """Return a catalog value as text, decoding bytes the driver may hand back."""
    return value.decode('utf-8') if isinstance(value, bytes) else str(value)


def _optional_int(value: Any) -> int | None:
    """Return a catalog number as an int, or None for NULL."""
    return None if value is None else int(value)


def read_columns(connection: Any, schema: str, table: str) -> tuple[Column, ...]:
    """Read a table's or view's columns.

    Parameters:
        connection: An open connection.
        schema: The schema.
        table: The table or view.

    Returns:
        The columns in order.
    """
    rows = query(
        connection,
        'SELECT COLUMN_NAME, COLUMN_TYPE, DATA_TYPE, IS_NULLABLE, COLUMN_DEFAULT, EXTRA, '
        'CHARACTER_SET_NAME, COLLATION_NAME, CHARACTER_MAXIMUM_LENGTH, DATETIME_PRECISION, '
        'GENERATION_EXPRESSION FROM information_schema.COLUMNS '
        'WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION',
        [schema, table],
    )
    columns = []
    for (
        name,
        column_type,
        data_type,
        nullable,
        default,
        extra,
        charset,
        collation,
        length,
        precision,
        generation,
    ) in rows:
        column_type = _text(column_type)
        data_type = _text(data_type).lower()
        extra = _text(extra).lower()
        columns.append(
            Column(
                name=_text(name),
                column_type=column_type,
                data_type=data_type,
                nullable=_text(nullable) == 'YES',
                default=None if default is None else _text(default),
                default_is_expression='default_generated' in extra,
                auto_increment='auto_increment' in extra,
                charset=None if charset is None else _text(charset),
                collation=None if collation is None else _text(collation),
                length=_optional_int(length),
                datetime_precision=_optional_int(precision)
                if _KIND_OF_TYPE.get(data_type) == 'datetime'
                else None,
                enum_values=enum_members(column_type) if data_type == 'enum' else (),
                generated=generation is not None and _text(generation) != '',
            )
        )
    return tuple(columns)


def _read_keys(connection: Any, schema: str, table: str) -> tuple[tuple[str, ...], tuple[Key, ...]]:
    """Read a table's primary key columns and its other keys.

    Raises:
        CopyError: For a key on an expression, or of a kind other than a B-tree, or a
            primary key with a descending part, since the copy's primary key keeps only
            its columns and PostgreSQL's would ascend.
    """
    rows = query(
        connection,
        'SELECT INDEX_NAME, NON_UNIQUE, COLUMN_NAME, SUB_PART, COLLATION, INDEX_TYPE, EXPRESSION '
        'FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s '
        'ORDER BY INDEX_NAME, SEQ_IN_INDEX',
        [schema, table],
    )
    parts: dict[str, list[KeyPart]] = {}
    unique: dict[str, bool] = {}
    for name, non_unique, column, prefix, collation, index_type, expression in rows:
        key = _text(name)
        if expression is not None or column is None:
            raise CopyError(f'{table}: key {key!r} indexes an expression, which no rule copies')
        if _text(index_type) != 'BTREE':
            raise CopyError(
                f'{table}: key {key!r} is a {_text(index_type)} key, which no rule copies'
            )
        parts.setdefault(key, []).append(
            KeyPart(
                column=_text(column),
                prefix=_optional_int(prefix),
                descending=collation is not None and _text(collation) == 'D',
            )
        )
        unique[key] = int(non_unique) == 0
    primary_parts = parts.pop('PRIMARY', [])
    if any(part.descending for part in primary_parts):
        raise CopyError(f'{table}: its primary key has a descending part, which no rule copies')
    primary = tuple(part.column for part in primary_parts)
    keys = tuple(Key(name, unique[name], tuple(parts[name])) for name in sorted(parts))
    return primary, keys


def _read_foreign_keys(connection: Any, schema: str, table: str) -> tuple[ForeignKey, ...]:
    """Read a table's foreign keys."""
    rows = query(
        connection,
        'SELECT k.CONSTRAINT_NAME, k.COLUMN_NAME, k.REFERENCED_TABLE_SCHEMA, '
        'k.REFERENCED_TABLE_NAME, k.REFERENCED_COLUMN_NAME, r.UPDATE_RULE, r.DELETE_RULE '
        'FROM information_schema.KEY_COLUMN_USAGE k '
        'JOIN information_schema.REFERENTIAL_CONSTRAINTS r '
        'ON r.CONSTRAINT_SCHEMA = k.CONSTRAINT_SCHEMA AND r.CONSTRAINT_NAME = k.CONSTRAINT_NAME '
        'AND r.TABLE_NAME = k.TABLE_NAME '
        'WHERE k.TABLE_SCHEMA = %s AND k.TABLE_NAME = %s AND k.REFERENCED_TABLE_NAME IS NOT NULL '
        'ORDER BY k.CONSTRAINT_NAME, k.ORDINAL_POSITION',
        [schema, table],
    )
    grouped: dict[str, dict[str, Any]] = {}
    for (
        name,
        column,
        referenced_schema,
        referenced_table,
        referenced_column,
        on_update,
        on_delete,
    ) in rows:
        if _text(referenced_schema) != schema:
            raise CopyError(f'{table}: foreign key {_text(name)!r} refers to another schema')
        entry = grouped.setdefault(
            _text(name),
            {
                'columns': [],
                'referenced_table': _text(referenced_table),
                'referenced_columns': [],
                'on_update': _text(on_update),
                'on_delete': _text(on_delete),
            },
        )
        entry['columns'].append(_text(column))
        entry['referenced_columns'].append(_text(referenced_column))
    return tuple(
        ForeignKey(
            name=name,
            columns=tuple(entry['columns']),
            referenced_table=entry['referenced_table'],
            referenced_columns=tuple(entry['referenced_columns']),
            on_update=entry['on_update'],
            on_delete=entry['on_delete'],
        )
        for name, entry in sorted(grouped.items())
    )


def read_table(connection: Any, schema: str, table: str) -> Table:
    """Read a base table's definition; its row count and maxima are filled in by the dump.

    The connection must read ``AUTO_INCREMENT`` fresh (``information_schema_stats_expiry``
    zero), which `read_definition` arranges.

    Parameters:
        connection: An open connection.
        schema: The schema.
        table: The table.

    Returns:
        The table, with no rows counted.

    Raises:
        CopyError: For a generated column, a column default that is an expression, a
            table without a primary key, or a key or type no rule copies.
    """
    columns = read_columns(connection, schema, table)
    for column in columns:
        if column.generated:
            raise CopyError(f'{table}.{column.name} is a generated column, which no rule copies')
        if column.default_is_expression:
            raise CopyError(
                f'{table}.{column.name} has an expression default, which no rule copies'
            )
        _ = column.kind
    primary, keys = _read_keys(connection, schema, table)
    if len(primary) == 0:
        raise CopyError(f'{table} has no primary key: its rows have no order to copy them in')
    auto_increment = query(
        connection,
        'SELECT AUTO_INCREMENT FROM information_schema.TABLES '
        'WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s',
        [schema, table],
    )[0][0]
    create = query(
        connection, f'SHOW CREATE TABLE {quote_identifier(schema)}.{quote_identifier(table)}'
    )
    return Table(
        name=table,
        columns=columns,
        primary_key=primary,
        keys=keys,
        foreign_keys=_read_foreign_keys(connection, schema, table),
        auto_increment=_optional_int(auto_increment)
        if any(column.auto_increment for column in columns)
        else None,
        create_statement=_text(create[0][1]),
    )


def _read_views(connection: Any, schema: str) -> tuple[View, ...]:
    """Read every view of a schema."""
    rows = query(
        connection,
        'SELECT TABLE_NAME, VIEW_DEFINITION, SECURITY_TYPE FROM information_schema.VIEWS '
        'WHERE TABLE_SCHEMA = %s ORDER BY TABLE_NAME',
        [schema],
    )
    usage: dict[str, list[str]] = {}
    for view, table in query(
        connection,
        'SELECT VIEW_NAME, TABLE_NAME FROM information_schema.VIEW_TABLE_USAGE '
        'WHERE VIEW_SCHEMA = %s AND TABLE_SCHEMA = %s ORDER BY VIEW_NAME, TABLE_NAME',
        [schema, schema],
    ):
        usage.setdefault(_text(view), []).append(_text(table))
    views = []
    for name, select, security in rows:
        view = _text(name)
        create = query(
            connection, f'SHOW CREATE VIEW {quote_identifier(schema)}.{quote_identifier(view)}'
        )
        views.append(
            View(
                name=view,
                columns=read_columns(connection, schema, view),
                select=_text(select),
                security_invoker=_text(security) == 'INVOKER',
                create_statement=_text(create[0][1]),
                reads=tuple(usage.get(view, [])),
            )
        )
    return tuple(views)


#: The MySQL variables the import sizes an index build from.
INDEX_BUILD_VARIABLES = ('innodb_ddl_buffer_size', 'innodb_ddl_threads', 'innodb_buffer_pool_size')


def read_index_build(connection: Any) -> dict[str, int]:
    """Read the variables the import sizes an index build from.

    Parameters:
        connection: An open connection.

    Returns:
        Each of `INDEX_BUILD_VARIABLES` with its session value.

    Raises:
        CopyError: If the server lacks one of them.
    """
    values = {
        _text(name): int(value)
        for name, value in query(
            connection,
            'SELECT VARIABLE_NAME, VARIABLE_VALUE FROM performance_schema.session_variables '
            'WHERE VARIABLE_NAME IN (%s, %s, %s)',
            INDEX_BUILD_VARIABLES,
        )
    }
    missing = [name for name in INDEX_BUILD_VARIABLES if name not in values]
    if len(missing) > 0:
        raise CopyError(f'the server has no {", ".join(missing)}')
    return values


def require_separable_names(definition: SchemaDefinition) -> None:
    """Refuse a definition holding a name the metrics of a load could not tell apart.

    Parameters:
        definition: The definition.

    Raises:
        CopyError: If a table, view or key name holds `NAME_SEPARATOR`, naming each.
    """
    named: list[Table | View] = [*definition.tables, *definition.views]
    dotted = [f'{found.name!r}' for found in named if NAME_SEPARATOR in found.name]
    dotted += [
        f'key {key.name!r} of {table.name!r}'
        for table in definition.tables
        for key in table.keys
        if NAME_SEPARATOR in key.name
    ]
    if len(dotted) > 0:
        raise CopyError(
            f'these names hold {NAME_SEPARATOR!r}, which the timings and sizes of a load '
            f'join names with, so that two of them could not be told apart: {", ".join(dotted)}'
        )


def read_definition(connection: Any, schema: str) -> SchemaDefinition:
    """Read a schema's definition: every base table and view, without rows.

    Parameters:
        connection: An open connection, which this sets to read statistics fresh.
        schema: The schema.

    Returns:
        The definition, with no rows counted.

    Raises:
        CopyError: If the schema does not exist or holds something no rule copies, such
            as a table, view or key whose name holds `NAME_SEPARATOR`.
    """
    query(connection, 'SET SESSION information_schema_stats_expiry = 0')
    found = query(
        connection,
        'SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME FROM information_schema.SCHEMATA '
        'WHERE SCHEMA_NAME = %s',
        [schema],
    )
    if len(found) == 0:
        raise CopyError(f'schema {schema!r} does not exist')
    tables = [
        _text(row[0])
        for row in query(
            connection,
            'SELECT TABLE_NAME FROM information_schema.TABLES '
            "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME",
            [schema],
        )
    ]
    definition = SchemaDefinition(
        schema=schema,
        charset=_text(found[0][0]),
        collation=_text(found[0][1]),
        server_version=_text(query(connection, 'SELECT VERSION()')[0][0]),
        tables=tuple(read_table(connection, schema, table) for table in tables),
        views=_read_views(connection, schema),
        index_build=read_index_build(connection),
    )
    require_separable_names(definition)
    return definition
