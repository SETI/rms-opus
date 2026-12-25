"""The application layout: which class each column of a dump falls in, read from the dump alone.

The web application runs on PostgreSQL in a layout that gives a column its type by its
class (`ColumnClass`):

- ``mult_id``: every text column of a mult field, a field whose ``param_info`` form type
  is one of `MULT_FORM_TYPES`, read as the application reads it
  (`opus_support.units.parse_form_type`). The application compares such a column with
  the ids of the ``mult`` table, which MySQL converts silently and PostgreSQL refuses
  between text and an integer, so the column becomes the integer type of ``mult.id``,
  or the narrowest wider one that holds every value
  (`benchmarks.brand_copy._pg_types.mult_id_type`). Every value must be an integer
  written as its decimal digits (`DECIMAL_INTEGER`), so that the integer prints back as
  the same text; the layout reads the column's row file and fails naming the table, the
  column and how many values are not (`ApplicationLayout.read`).
- ``c_upper``: every other text column whose MySQL character set is ASCII, and every
  string-search column whatever its character set. Collation ``C``, so that patterns
  and regular expressions run on it, and an ``upper()`` twin of every index on it, so
  that equality, sorting and prefix patterns that MySQL folds by case use an index.
- ``icu_level1``: every other text column. A nondeterministic ICU collation of
  primary strength, which compares, groups and sorts ASCII text as MySQL's case- and
  accent-insensitive collations do; outside ASCII the two can differ.
- ``timestamptz``: every MySQL ``datetime`` and ``timestamp`` column, whose value the
  copy reads as UTC.

A **string-search column** is one the web application searches by text: a field whose
``param_info`` row has the form type `STRING_SEARCH_FORM_TYPE`. The layout reads those
rows, and the mult fields', from the dump's own ``param_info`` row file, the table the
application itself reads to decide how a field is searched, so it describes the import
that was dumped and needs no server. A ``param_info`` row names a table or a view by its
category; a view's field is the column of that name in the base table the view reads,
which is where the copy holds it. A field the dump cannot place fails the layout,
naming the field, with one exception: a mult field whose category names no table or
view of the dump has no stored column of its own and nothing to type, and the layout
records it (``unstored_mult_fields``).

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

import enum
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from benchmarks.brand_copy._definition import CopyError
from benchmarks.brand_copy._dump import rows_file
from benchmarks.brand_copy._values import unescape_field
from benchmarks.pg_dialect import quote_identifier
from opus_support.units import parse_form_type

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

#: The form type of a field searched by text.
STRING_SEARCH_FORM_TYPE = 'STRING'

#: The form types of a mult field, without the format and unit `parse_form_type` takes off.
MULT_FORM_TYPES = frozenset({'GROUP', 'MULTIGROUP'})

#: The table whose ids a mult field's column holds, and its id column.
MULT_TABLE = 'mult'
MULT_ID_COLUMN = 'id'

#: A non-negative integer as its decimal digits, without a sign or a leading zero.
DECIMAL_INTEGER = re.compile(r'0|[1-9][0-9]*')

#: The most digits of a mult id that are converted to a number. Every integer type the
#: layout can give holds fewer (the widest, ``numeric(20,0)``, holds 20), so a longer
#: value is counted as ``10 ** DIGITS_CONVERTED``, larger than each, rather than
#: converted, which Python refuses past a few thousand digits.
DIGITS_CONVERTED = 21

#: The MySQL character set whose columns are ``c_upper`` whether searched or not.
ASCII_CHARSET = 'ascii'

#: The MySQL collations an ``icu_level1`` column may have: those that, like the ICU
#: collation at primary strength, ignore case and accents and are ``NO PAD``, so that a
#: trailing space counts. ``utf8mb4_0900_ai_ci`` is the root locale's, as the ICU
#: collation's is; another ``_0900_`` collation either tells case or accents apart or
#: follows a language's rules.
ICU_LEVEL1_SOURCE_COLLATIONS = frozenset({'utf8mb4_0900_ai_ci'})

#: The collation the load creates in the copy's schema for the ``icu_level1`` columns,
#: and its ICU locale: the root locale at primary strength, which ignores case and
#: accents.
ICU_LEVEL1_COLLATION = 'case_accent_insensitive'
ICU_LEVEL1_LOCALE = 'und-u-ks-level1'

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


class ColumnClass(enum.StrEnum):
    """A column's class in the application layout, as the module describes each."""

    C_UPPER = 'c_upper'
    ICU_LEVEL1 = 'icu_level1'
    MULT_ID = 'mult_id'
    TIMESTAMPTZ = 'timestamptz'


#: The classes of text the copy compares as text, whose every value must be ASCII.
TEXT_CLASSES = frozenset({ColumnClass.C_UPPER, ColumnClass.ICU_LEVEL1})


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

    Each form type is read as the application reads it (`parse_form_type`), so that a
    format or a unit after the type leaves the type as it is.

    Parameters:
        directory: The dump directory.
        definition: Its definition.

    Returns:
        The columns a field of form type `STRING_SEARCH_FORM_TYPE` names, each text; the
        text columns a field of one of `MULT_FORM_TYPES` names (a mult field's column of
        another kind, such as an integer or a JSON list, keeps its type); and the mult
        fields whose category names no table or view.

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
        form = parse_form_type(form_type)[0]
        if form == STRING_SEARCH_FORM_TYPE:
            for table, column in _placed(definition, category, name, 'string-search'):
                if column.kind != 'text':
                    raise CopyError(
                        f'{PARAM_INFO_TABLE} names {category}.{name} a string-search field, '
                        f'and {table.name}.{column.name} is {column.column_type}, not text'
                    )
                string_search.add(column_key(table.name, column.name))
        elif form in MULT_FORM_TYPES:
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


def classify(column: Column, *, string_search: bool, mult_id: bool = False) -> ColumnClass | None:
    """Return a column's class in the application layout.

    Parameters:
        column: The column.
        string_search: Whether it is a string-search column.
        mult_id: Whether it is a text column of a mult field.

    Returns:
        ``mult_id`` for a text column of a mult field; ``c_upper`` for any other text
        column of character set `ASCII_CHARSET` or a string-search one; ``icu_level1`` for
        any other text column; ``timestamptz`` for a date-and-time column; and None for
        any other kind, whose type the layout leaves as it is.
    """
    kind = column.kind
    if kind == 'text':
        if mult_id:
            return ColumnClass.MULT_ID
        if column.charset == ASCII_CHARSET or string_search:
            return ColumnClass.C_UPPER
        return ColumnClass.ICU_LEVEL1
    if kind == 'datetime':
        return ColumnClass.TIMESTAMPTZ
    return None


@dataclass(frozen=True)
class ApplicationLayout:
    """The class of every column of a dump that the application layout gives a type.

    Attributes:
        classes: Each classed column's class, by `column_key`, in table and column order.
        string_search: The string-search columns, by `column_key`.
        mult_id_largest: Each ``mult_id`` column's largest value, by `column_key`, None
            for a column holding none.
        mult: The ``mult`` table, whose id column's type the ``mult_id`` columns take;
            None when the dump has no such table.
        unstored_mult: The mult fields, as ``<category>.<name>``, whose category names
            no table or view, so that they have no column to type.
    """

    classes: dict[str, ColumnClass]
    string_search: frozenset[str]
    mult_id_largest: dict[str, int | None] = field(default_factory=dict)
    mult: Table | None = None
    unstored_mult: frozenset[str] = frozenset()

    @classmethod
    def build(
        cls,
        definition: SchemaDefinition,
        string_search: frozenset[str],
        mult_id_largest: dict[str, int | None] | None = None,
        unstored_mult: frozenset[str] = frozenset(),
    ) -> ApplicationLayout:
        """Classify every column of a definition.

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
        classes = {}
        refused = []
        for table in definition.tables:
            for column in table.columns:
                key = column_key(table.name, column.name)
                found = classify(column, string_search=key in string_search, mult_id=key in largest)
                if found is not None:
                    classes[key] = found
                if (
                    found is ColumnClass.ICU_LEVEL1
                    and column.collation not in ICU_LEVEL1_SOURCE_COLLATIONS
                ):
                    refused.append(f'{table.name}.{column.name} ({column.collation})')
        if len(refused) > 0:
            raise CopyError(f'{ICU_LEVEL1_COLLATION_FAILURE}: {", ".join(refused)}')
        mult = next((table for table in definition.tables if table.name == MULT_TABLE), None)
        if len(largest) > 0 and mult is None:
            raise CopyError(
                f'the dump holds mult fields in text columns ({", ".join(sorted(largest))}) '
                f'and no {MULT_TABLE} table, whose id type they take'
            )
        return cls(
            classes=classes,
            string_search=string_search,
            mult_id_largest=largest,
            mult=mult,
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

    def columns_of(self, table: Table, column_class: ColumnClass) -> list[Column]:
        """Return a table's columns of one class, in column order.

        Parameters:
            table: The table.
            column_class: The class.

        Returns:
            The columns.
        """
        return [
            column for column in table.columns if self.column_class(table, column) is column_class
        ]

    def upper_columns(self, table: Table) -> frozenset[str]:
        """Return the columns of a table that every index on them twins on ``upper()``.

        Parameters:
            table: The table.

        Returns:
            The names of its ``c_upper`` columns.
        """
        return frozenset(column.name for column in self.columns_of(table, ColumnClass.C_UPPER))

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
