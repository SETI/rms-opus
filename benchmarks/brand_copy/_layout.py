"""The application layout of a dump: each column's class, read from the dump alone.

The web application runs on PostgreSQL in a layout whose rules are the import's
(`opus_import.importdb.pg_layout.column_types`): a column's class (`ColumnClass`) gives
its type and collation, and a text column's class depends on its search field. This
module reads what those rules need of a dump that only the dump holds, and what the copy
checks of a dump before it lays it out:

- A **string-search column** is one the web application searches by text: a field whose
  ``param_info`` row has the form type ``STRING``; a **mult field's text column** is one
  whose field's form type is ``GROUP`` or ``MULTIGROUP``
  (`opus_import.importdb.pg_layout.column_types.search_role`). The layout reads those
  rows from the dump's own ``param_info`` row file, the table the application itself
  reads to decide how a field is searched, so it describes the import that was dumped
  and needs no server. A ``param_info`` row names a table or a view by its category; a
  view's field is the column of that name in the base table the view reads, which is
  where the copy holds it. A field the dump cannot place fails the layout, naming the
  field, with one exception: a mult field whose category names no table or view of the
  dump has no stored column of its own and nothing to type, and the layout records it
  (``unstored_mult_fields``).
- A mult field's text column becomes the integer type of ``mult.id``. Every value must
  be an integer written as its decimal digits (`DECIMAL_INTEGER`), so that the integer
  prints back as the same text, and no larger than that type holds; the layout reads
  the column's row file and fails naming the table, the column and how many values are
  not (`ApplicationLayout.read`, `ApplicationLayout.mult_id_types`).

Both text classes reproduce MySQL's comparisons only while every value they hold is
ASCII: ``upper()`` under ``C`` folds ASCII letters alone and byte order is MySQL's order
only for ASCII, and the ICU collation's equality and order can differ from MySQL's
outside ASCII. A ``c_upper`` value must also not end in a space, which MySQL's ASCII
collation ignores and ``C`` does not. An ``icu_level1`` column's MySQL collation must be
one of `ICU_LEVEL1_SOURCE_COLLATIONS`, which compare case, accents and a trailing space
as the ICU collation does; the layout refuses any other. `stored_text_problems`
counts, on the PostgreSQL copy, the values of each text column that break its class's
condition. Both checks guard what is stored; nothing repairs a value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from benchmarks.brand_copy._definition import CopyError
from benchmarks.brand_copy._dump import rows_file
from benchmarks.brand_copy._pg_layout import described_column, described_table
from benchmarks.brand_copy._values import unescape_field
from opus_import.importdb.pg_layout.column_types import (
    INTEGER_LIMITS,
    MULT_ID_COLUMN,
    MULT_TABLE,
    TEXT_CLASSES,
    ColumnClass,
    column_class,
    search_role,
)
from opus_import.importdb.pg_layout.layout import mult_id_type
from opus_import.importdb.pg_layout.model import SearchRole
from opus_import.importdb.pg_layout.names import quote_identifier

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    import psycopg

    from benchmarks.brand_copy._definition import Column, SchemaDefinition, Table

#: The name a load and its record give the application layout.
APPLICATION_LAYOUT = 'application'

#: The table that lists every search field, its form type among its columns.
PARAM_INFO_TABLE = 'param_info'

#: The ``param_info`` columns that name a field's table or view, its column, and its form.
PARAM_INFO_CATEGORY = 'category_name'
PARAM_INFO_NAME = 'name'
PARAM_INFO_FORM_TYPE = 'form_type'

#: A non-negative integer as its decimal digits, without a sign or a leading zero.
DECIMAL_INTEGER = re.compile(r'0|[1-9][0-9]*')

#: The most digits of a mult id that are converted to a number. Every integer type the
#: layout gives holds fewer (the widest, ``bigint``, holds 19), so a longer value is
#: counted as ``10 ** DIGITS_CONVERTED``, larger than each, rather than converted, which
#: Python refuses past a few thousand digits.
DIGITS_CONVERTED = 21

#: The MySQL collations an ``icu_level1`` column may have: those that, like the ICU
#: collation at primary strength, ignore case and accents and are ``NO PAD``, so that a
#: trailing space counts. ``utf8mb4_0900_ai_ci`` is the root locale's, as the ICU
#: collation's is; another ``_0900_`` collation either tells case or accents apart or
#: follows a language's rules.
ICU_LEVEL1_SOURCE_COLLATIONS = frozenset({'utf8mb4_0900_ai_ci'})

#: What a failure of the stored-text check says before it names each column.
STORED_TEXT_FAILURE = (
    'the application layout compares text as MySQL does only while every value of a '
    'c_upper or icu_level1 column is ASCII and no c_upper value ends in a space; these '
    'columns hold values that break that, and the layout cannot carry them:'
)

#: What a refusal of an ``icu_level1`` column of another collation says before it names
#: each column.
ICU_LEVEL1_COLLATION_FAILURE = (
    'these icu_level1 columns have a MySQL collation that does not compare case, accents '
    'and trailing spaces as the case- and accent-insensitive ICU collation does; the '
    f'application layout takes only {", ".join(sorted(ICU_LEVEL1_SOURCE_COLLATIONS))} for them'
)

#: What a failure of the mult-id check says before it names each column.
MULT_ID_FAILURE = (
    "the application layout gives a mult field's text column the integer type of mult.id, "
    'which needs every value to be an integer written as its decimal digits; these columns '
    'hold values that are not, and the layout cannot carry them:'
)


def column_key(table: str, column: str) -> str:
    """Return the ``<table>.<column>`` key the layout and its record name a column by.

    Parameters:
        table: The table's name.
        column: The column's name.

    Returns:
        Both, joined by a dot.
    """
    return f'{table}.{column}'


def _read_fields(
    directory: Path, table: Table, names: tuple[str, ...]
) -> Iterator[list[str | None]]:
    """Yield the named columns' values of each row of a table's row file, None for NULL."""
    positions = [table.columns.index(table.column(name)) for name in names]
    with rows_file(directory, table.name).open(encoding='utf-8', newline='\n') as stream:
        for line in stream:
            fields = line.removesuffix('\n').split('\t')
            yield [unescape_field(fields[position]) for position in positions]


def _field_columns(
    definition: SchemaDefinition, category: str, name: str
) -> list[tuple[Table, Column]] | None:
    """Return the base-table columns a ``param_info`` field names.

    Returns:
        Each column of that name in the table the category names, or in the base tables
        the view it names reads; None when the category names no table or view.
    """
    tables = {table.name: table for table in definition.tables}
    views = {view.name: view for view in definition.views}
    if category in tables:
        candidates = [tables[category]]
    elif category in views:
        candidates = [tables[read] for read in views[category].reads if read in tables]
    else:
        return None
    return [
        (table, column)
        for table in candidates
        for column in table.columns
        if column.name.lower() == name.lower()
    ]


@dataclass(frozen=True)
class SearchFields:
    """The columns of a dump that its ``param_info`` rows give a class of their own.

    Attributes:
        string_search: Each string-search column, by `column_key`.
        mult_text: Each text column of a mult field, by `column_key`.
        unstored_mult: Each mult field, as ``<category>.<name>``, whose category names
            no table or view of the dump.
    """

    string_search: frozenset[str] = frozenset()
    mult_text: frozenset[str] = frozenset()
    unstored_mult: frozenset[str] = frozenset()


def _placed(
    definition: SchemaDefinition, category: str, name: str, kind: str
) -> list[tuple[Table, Column]]:
    """Return the columns a field names, refusing a field the dump cannot place."""
    columns = _field_columns(definition, category, name)
    if columns is None or len(columns) == 0:
        raise CopyError(
            f'{PARAM_INFO_TABLE} names {kind} field {category}.{name}, and no table of the '
            f'dump that {category} names or reads has that column'
        )
    return columns


def search_fields(directory: Path, definition: SchemaDefinition) -> SearchFields:
    """Read a dump's string-search columns and mult fields' text columns from ``param_info``.

    Each form type is read as the application reads it
    (`opus_import.importdb.pg_layout.column_types.search_role`), so that a format or a
    unit after the type leaves the type as it is.

    Parameters:
        directory: The dump directory.
        definition: Its definition.

    Returns:
        The columns a string-search field names, each text; the text columns a mult
        field names (a mult field's column of another kind, such as an integer or a JSON
        list, keeps its type); and the mult fields whose category names no table or
        view.

    Raises:
        CopyError: If the dump holds no ``param_info`` table; if a string-search field
            names a table or view the dump lacks, a column no such table has, or a column
            that is not text; or if a mult field's table or view lacks its column.
    """
    tables = {table.name: table for table in definition.tables}
    if PARAM_INFO_TABLE not in tables:
        raise CopyError(
            f'the dump holds no {PARAM_INFO_TABLE} table, which names the string-search and '
            'mult columns the application layout needs'
        )
    names = (PARAM_INFO_CATEGORY, PARAM_INFO_NAME, PARAM_INFO_FORM_TYPE)
    string_search: set[str] = set()
    mult_text: set[str] = set()
    unstored_mult: set[str] = set()
    for category, name, form_type in _read_fields(directory, tables[PARAM_INFO_TABLE], names):
        if category is None or name is None or form_type is None:
            continue
        role = search_role(form_type)
        if role is SearchRole.STRING:
            for table, column in _placed(definition, category, name, 'string-search'):
                if column.kind != 'text':
                    raise CopyError(
                        f'{PARAM_INFO_TABLE} names {category}.{name} a string-search field, '
                        f'and {table.name}.{column.name} is {column.column_type}, not text'
                    )
                string_search.add(column_key(table.name, column.name))
        elif role is SearchRole.MULT:
            if _field_columns(definition, category, name) is None:
                unstored_mult.add(f'{category}.{name}')
                continue
            mult_text.update(
                column_key(table.name, column.name)
                for table, column in _placed(definition, category, name, 'mult')
                if column.kind == 'text'
            )
    return SearchFields(
        string_search=frozenset(string_search),
        mult_text=frozenset(mult_text),
        unstored_mult=frozenset(unstored_mult),
    )


@dataclass(frozen=True)
class IntegerText:
    """What a text column's values are as integers.

    Attributes:
        not_integer: How many non-NULL values are not `DECIMAL_INTEGER`.
        largest: The largest value that is, or None when none is; a value of more than
            `DIGITS_CONVERTED` digits counts as ``10 ** DIGITS_CONVERTED``.
    """

    not_integer: int = 0
    largest: int | None = None


def integer_text(values: Iterator[str | None]) -> IntegerText:
    """Measure how many of a column's values are integers written as their decimal digits.

    Parameters:
        values: The column's values, None for NULL.

    Returns:
        The count of values that are not, and the largest that is.
    """
    not_integer = 0
    largest: int | None = None
    for value in values:
        if value is None:
            continue
        if DECIMAL_INTEGER.fullmatch(value) is None:
            not_integer += 1
        else:
            number = int(value) if len(value) <= DIGITS_CONVERTED else 10**DIGITS_CONVERTED
            largest = number if largest is None else max(largest, number)
    return IntegerText(not_integer=not_integer, largest=largest)


def _search_role(
    key: str, string_search: frozenset[str], mult: frozenset[str]
) -> SearchRole | None:
    """Return the search role of the column a `column_key` names."""
    if key in mult:
        return SearchRole.MULT
    if key in string_search:
        return SearchRole.STRING
    return None


@dataclass(frozen=True)
class ApplicationLayout:
    """The class of every column of a dump that the application layout gives a type.

    Attributes:
        classes: Each classed column's class, by `column_key`, in table and column order.
        string_search: The string-search columns, by `column_key`.
        mult_id_largest: Each ``mult_id`` column's largest value, by `column_key`, None
            for a column holding none.
        mult_id_type: The type of ``mult.id``, which the ``mult_id`` columns take; None
            when the dump has no ``mult`` table.
        unstored_mult: The mult fields, as ``<category>.<name>``, whose category names
            no table or view, so that they have no column to type.
    """

    classes: dict[str, ColumnClass]
    string_search: frozenset[str]
    mult_id_largest: dict[str, int | None] = field(default_factory=dict)
    mult_id_type: str | None = None
    unstored_mult: frozenset[str] = frozenset()

    @classmethod
    def build(
        cls,
        definition: SchemaDefinition,
        string_search: frozenset[str],
        mult_id_largest: dict[str, int | None] | None = None,
        unstored_mult: frozenset[str] = frozenset(),
    ) -> ApplicationLayout:
        """Classify every column of a definition by the import's rules.

        Parameters:
            definition: The dump's definition.
            string_search: Its string-search columns.
            mult_id_largest: Its mult fields' text columns, each with its largest value;
                None for none.
            unstored_mult: Its mult fields that have no column (`SearchFields`).

        Returns:
            The layout.

        Raises:
            CopyError: If a mult field's text column is given and the definition has no
                ``mult`` table; or, starting with `ICU_LEVEL1_COLLATION_FAILURE`, naming
                each ``icu_level1`` column, by table, column and collation, whose MySQL
                collation is not one of `ICU_LEVEL1_SOURCE_COLLATIONS`.
        """
        largest = mult_id_largest or {}
        mult = frozenset(largest)
        classes = {}
        refused = []
        for table in definition.tables:
            for column in table.columns:
                key = column_key(table.name, column.name)
                role = _search_role(key, string_search, mult)
                found = column_class(described_column(column, role))
                if found is not None:
                    classes[key] = found
                if (
                    found is ColumnClass.ICU_LEVEL1
                    and column.collation not in ICU_LEVEL1_SOURCE_COLLATIONS
                ):
                    refused.append(f'{table.name}.{column.name} ({column.collation})')
        if len(refused) > 0:
            raise CopyError(f'{ICU_LEVEL1_COLLATION_FAILURE}: {", ".join(refused)}')
        mult_table = next((t for t in definition.tables if t.name == MULT_TABLE), None)
        if len(largest) > 0 and mult_table is None:
            raise CopyError(
                f'the dump holds mult fields in text columns ({", ".join(sorted(largest))}) '
                f'and no {MULT_TABLE} table, whose id type they take'
            )
        id_type = None if mult_table is None else mult_id_type([described_table(mult_table, {})])
        return cls(
            classes=classes,
            string_search=string_search,
            mult_id_largest=largest,
            mult_id_type=id_type,
            unstored_mult=unstored_mult,
        )

    @classmethod
    def read(cls, directory: Path, definition: SchemaDefinition) -> ApplicationLayout:
        """Classify every column of a dump directory, reading nothing but its files.

        The row file of each table holding a mult field's text column is read, to check
        that every value is an integer written as its decimal digits and to find the
        largest.

        Parameters:
            directory: The dump directory.
            definition: Its definition.

        Returns:
            The layout.

        Raises:
            CopyError: As `search_fields` raises it; or, starting with `MULT_ID_FAILURE`,
                naming each mult field's text column and how many of its values are not
                integers.
        """
        fields = search_fields(directory, definition)
        largest: dict[str, int | None] = {}
        problems = []
        for table in definition.tables:
            for column in table.columns:
                key = column_key(table.name, column.name)
                if key not in fields.mult_text:
                    continue
                measured = integer_text(
                    value for (value,) in _read_fields(directory, table, (column.name,))
                )
                if measured.not_integer > 0:
                    problems.append(
                        f'{key}: {measured.not_integer} values are not an integer written '
                        'as its decimal digits'
                    )
                largest[key] = measured.largest
        if len(problems) > 0:
            raise CopyError(MULT_ID_FAILURE + '\n' + '\n'.join(problems))
        return cls.build(definition, fields.string_search, largest, fields.unstored_mult)

    def column_class(self, table: Table, column: Column) -> ColumnClass | None:
        """Return a column's class.

        Parameters:
            table: The table.
            column: The column.

        Returns:
            Its class, or None for a column of a kind the layout leaves as it is.
        """
        return self.classes.get(column_key(table.name, column.name))

    def search_roles(self) -> dict[str, dict[str, SearchRole]]:
        """Return the search role of each column that has one, by table and column name.

        Returns:
            ``STRING`` for each string-search column, ``MULT`` for each mult field's text
            column.
        """
        roles: dict[str, dict[str, SearchRole]] = {}
        for keys, role in (
            (self.string_search, SearchRole.STRING),
            (self.mult_id_largest, SearchRole.MULT),
        ):
            for key in keys:
                table, column = key.split('.', 1)
                roles.setdefault(table, {})[column] = role
        return roles

    def mult_id_types(self) -> dict[str, str]:
        """Return the type each mult field's text column is converted to.

        Returns:
            `mult_id_type` for each ``mult_id`` column, by `column_key`.

        Raises:
            CopyError: If a ``mult_id`` column holds a value larger than that type holds,
                naming each such column.
        """
        types = {
            key: self.mult_id_type
            for key, found in self.classes.items()
            if found is ColumnClass.MULT_ID and self.mult_id_type is not None
        }
        too_large = sorted(
            key
            for key, value in self.mult_id_largest.items()
            if key in types and value is not None and value > INTEGER_LIMITS[types[key]]
        )
        if len(too_large) > 0:
            raise CopyError(
                'the application layout gives each mult field text column the type of '
                f'{MULT_TABLE}.{MULT_ID_COLUMN}, {self.mult_id_type}, and '
                f'{", ".join(too_large)} holds a value larger than it holds '
                f'({INTEGER_LIMITS[str(self.mult_id_type)]})'
            )
        return types

    def counts(self) -> dict[str, int]:
        """Return how many columns fall in each class.

        Returns:
            The count of each class, by its value, every class named.
        """
        return {
            member.value: sum(1 for found in self.classes.values() if found is member)
            for member in ColumnClass
        }

    def to_record(self) -> dict[str, Any]:
        """Return what a load records of the layout, and what ``verify`` compares.

        Returns:
            ``layout`` (`APPLICATION_LAYOUT`), ``column_classes`` (each classed column's
            class by `column_key`), ``string_search_columns`` and
            ``unstored_mult_fields`` (each sorted).
        """
        return {
            'layout': APPLICATION_LAYOUT,
            'column_classes': {key: found.value for key, found in self.classes.items()},
            'string_search_columns': sorted(self.string_search),
            'unstored_mult_fields': sorted(self.unstored_mult),
        }


def stored_text_statement(schema: str, table: str, columns: list[tuple[str, bool]]) -> str:
    """Return the statement that counts the values of some columns the layout cannot hold.

    Parameters:
        schema: The copy's PostgreSQL schema.
        table: The table.
        columns: Its text columns, each with whether its values may not end in a space
            (a ``c_upper`` column's may not).

    Returns:
        One ``SELECT`` of, for each column in order, the count of values holding a
        character outside ASCII (more UTF-8 bytes than characters), then, for a column
        whose values may not end in a space, the count of those that do, compared by
        bytes whatever the column's collation.
    """
    counts = []
    for column, no_trailing_space in columns:
        name = quote_identifier(column)
        counts.append(
            f"count(*) FILTER (WHERE octet_length(convert_to({name}, 'UTF8')) <> "
            f'char_length({name}))'
        )
        if no_trailing_space:
            counts.append(f'count(*) FILTER (WHERE right({name}, 1) COLLATE "C" = \' \')')
    source = f'{quote_identifier(schema)}.{quote_identifier(table)}'
    return f'SELECT {", ".join(counts)} FROM {source}'  # nosec B608 - quoted identifiers


def stored_text_problems(
    connection: psycopg.Connection[Any],
    schema: str,
    definition: SchemaDefinition,
    layout: ApplicationLayout,
) -> list[str]:
    """Count, in the PostgreSQL copy, the values of each text column the layout cannot hold.

    Every value of a ``c_upper`` or ``icu_level1`` column must be ASCII, and no
    ``c_upper`` value may end in a space.

    Parameters:
        connection: A connection to the copy's database.
        schema: The copy's schema.
        definition: The dump's definition.
        layout: The layout.

    Returns:
        One line per column and condition broken, naming the class, the table, the
        column and how many values break it; empty when every value fits.
    """
    problems = []
    for table in definition.tables:
        columns = [
            (column.name, found)
            for column in table.columns
            if (found := layout.column_class(table, column)) is not None and found in TEXT_CLASSES
        ]
        if len(columns) == 0:
            continue
        statement = stored_text_statement(
            schema, table.name, [(name, found is ColumnClass.C_UPPER) for name, found in columns]
        )
        row = connection.execute(statement).fetchone()
        assert row is not None
        counts = iter(int(count) for count in row)
        for name, found in columns:
            where = f'{found.value} column {table.name}.{name}'
            outside = next(counts)
            if outside > 0:
                problems.append(f'{where}: {outside} values hold a character outside ASCII')
            if found is ColumnClass.C_UPPER:
                trailing = next(counts)
                if trailing > 0:
                    problems.append(f'{where}: {trailing} values end in a space')
    return problems
