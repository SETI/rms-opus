"""The PostgreSQL type, collation and default of each column, and the class that decides them.

The web application runs on PostgreSQL in a layout that gives a column its type by its
class (`ColumnClass`):

- ``mult_id``: a text column of a mult field (`opus_import.importdb.pg_layout.model.
  SearchRole.MULT`). The application compares such a column with the ids of the
  ``mult`` table, which PostgreSQL refuses between text and an integer, so the column
  takes the integer type of ``mult.id``.
- ``c_upper``: every other text column limited to ASCII, and every text column of a
  string-search field. Collation ``"C"``, so that patterns and regular expressions run
  on it, and an ``upper()`` twin of every index on it, so that equality, sorting and
  prefix patterns that fold case use an index.
- ``icu_level1``: every other text column. The nondeterministic ICU collation of
  primary strength (`APPLICATION_TEXT_COLLATION`), which compares, groups and sorts
  ASCII text ignoring case and accents.
- ``timestamptz``: every date-and-time column, ``timestamp with time zone``, its value
  in UTC.

The type map:

- An integer is the signed type of its declared width, ``smallint`` for one or two
  bytes, ``integer`` for three or four, ``bigint`` for eight, whatever the values stored
  (`INTEGER_TYPE_BY_WIDTH`); a column named in `WIDENED_INTEGER_COLUMNS` takes the type
  named there. A value past the type's largest (`INTEGER_LIMITS`) is refused where it
  is written.
- A floating-point number is ``real`` (4 bytes) or ``double precision`` (8): the same
  IEEE formats.
- A decimal is ``numeric`` of the same precision and scale.
- Text with a largest length is ``varchar`` of it, other text ``text``, each with its
  collation.
- An enum is an enum type of its own (`opus_import.importdb.pg_layout.names.
  enum_type_name`), of the same values in the same order, so that it sorts by position.
- Binary is ``bytea``; a date is ``date``; JSON is ``jsonb``, which compares parsed
  values.

A layout may instead give every text column one collation (`TextStyle`), with no class,
no ``mult_id`` conversion and no time zone.
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass

from opus_import.importdb.pg_layout.model import (
    Column,
    LayoutModelError,
    SearchRole,
    ValueKind,
)
from opus_import.importdb.pg_layout.names import (
    enum_type_name,
    qualified,
    quote_identifier,
    quote_literal,
)
from opus_support.units import parse_form_type

#: The ``param_info`` form type of a field searched by text.
STRING_SEARCH_FORM_TYPE = 'STRING'

#: The ``param_info`` form types of a mult field, without the format and unit
#: `opus_support.units.parse_form_type` takes off.
MULT_FORM_TYPES = frozenset({'GROUP', 'MULTIGROUP'})

#: The table whose ids a mult field's column holds, and its id column.
MULT_TABLE = 'mult'
MULT_ID_COLUMN = 'id'

#: The integer type of each declared width.
INTEGER_TYPE_BY_WIDTH = {1: 'smallint', 2: 'smallint', 3: 'integer', 4: 'integer', 8: 'bigint'}

#: The columns given a wider integer type than their width's, by table and column. A
#: file's size passes the largest ``integer`` at complete scale. A bundle's number, which
#: is never reused, is two unsigned bytes, whose values pass the largest ``smallint``; no
#: other column holds or references it.
WIDENED_INTEGER_COLUMNS = {
    ('obs_files', 'size'): 'bigint',
    ('import_bundle', 'bundle_number'): 'integer',
}

#: The largest value of each integer type the layout gives.
INTEGER_LIMITS = {'smallint': 2**15 - 1, 'integer': 2**31 - 1, 'bigint': 2**63 - 1}

#: The type of each floating-point width.
REAL_TYPE_BY_WIDTH = {4: 'real', 8: 'double precision'}

#: The name of the collation every ``icu_level1`` column has, which a load creates in
#: each schema, and its ICU locale: the root locale at primary strength, which ignores
#: case and accents.
ICU_LEVEL1_COLLATION = 'case_accent_insensitive'
ICU_LEVEL1_LOCALE = 'und-u-ks-level1'

#: The collation of every ``c_upper`` column.
C_COLLATION_NAME = 'C'


class ColumnClass(enum.StrEnum):
    """A column's class in the application layout, as the module describes each."""

    C_UPPER = 'c_upper'
    ICU_LEVEL1 = 'icu_level1'
    MULT_ID = 'mult_id'
    TIMESTAMPTZ = 'timestamptz'


#: The classes of text compared as text, whose every value must be ASCII.
TEXT_CLASSES = frozenset({ColumnClass.C_UPPER, ColumnClass.ICU_LEVEL1})


@dataclass(frozen=True)
class Collation:
    """A collation a text column names.

    Either the database has it already, and a column names it unqualified, as a
    ``COLLATE`` clause finds it; or it is created in the layout's schema, before any
    table, from an ICU locale, and a column names it qualified by that schema.

    Attributes:
        name: Its name.
        icu_locale: The ICU locale it is created from; None for a collation the database
            has.
        deterministic: Whether a created collation equates two strings only when their
            bytes are equal; a nondeterministic one equates strings its locale's
            strength does not tell apart, such as ``a`` and ``Á`` at primary strength.
    """

    name: str = C_COLLATION_NAME
    icu_locale: str | None = None
    deterministic: bool = True

    @property
    def created(self) -> bool:
        """Whether the collation is created in the layout's schema."""
        return self.icu_locale is not None

    def reference(self, schema: str) -> str:
        """Return the collation's name as a ``COLLATE`` clause writes it.

        Parameters:
            schema: The layout's schema, which holds a created collation.

        Returns:
            The quoted name, qualified by the schema for a created collation.
        """
        if self.created:
            return qualified(schema, self.name)
        return quote_identifier(self.name)

    def create_statement(self, schema: str, *, if_not_exists: bool = False) -> str:
        """Return the statement that creates the collation in the layout's schema.

        Parameters:
            schema: The schema.
            if_not_exists: True to leave alone a collation of that name the schema has.

        Returns:
            ``CREATE COLLATION``, with ``IF NOT EXISTS`` when asked for, with provider
            ``icu``, the locale and the determinism.

        Raises:
            ValueError: For a collation the database has, which is not created.
        """
        if self.icu_locale is None:
            raise ValueError(f'collation {self.name!r} is not created from an ICU locale')
        deterministic = 'true' if self.deterministic else 'false'
        exists = 'IF NOT EXISTS ' if if_not_exists else ''
        return (
            f'CREATE COLLATION {exists}{self.reference(schema)} (provider = icu, '
            f'locale = {quote_literal(self.icu_locale)}, deterministic = {deterministic})'
        )


#: The collation of every ``c_upper`` column.
C_COLLATION = Collation()

#: The collation of every ``icu_level1`` column, created in each schema.
APPLICATION_TEXT_COLLATION = Collation(
    ICU_LEVEL1_COLLATION, icu_locale=ICU_LEVEL1_LOCALE, deterministic=False
)


@dataclass(frozen=True)
class TextStyle:
    """How a layout types text and times.

    Attributes:
        collation: None for the application layout, in which each column's class
            decides; otherwise the one collation every text column gets, with no column
            class, a mult field's text column kept as text and every date and time
            without a zone.
    """

    collation: Collation | None = None

    @property
    def classed(self) -> bool:
        """Whether columns are typed by their class."""
        return self.collation is None


#: The application layout's style.
APPLICATION_STYLE = TextStyle()


def search_role(form_type: str | None) -> SearchRole | None:
    """Return the role a ``param_info`` form type gives its field's column.

    The form type is read as the web application reads it, so that a format or a unit
    after the type leaves the type as it is.

    Parameters:
        form_type: The form type, such as ``STRING`` or ``GROUP:range_cassini_rev_no``,
            or None for a column that is no search field.

    Returns:
        ``STRING`` for `STRING_SEARCH_FORM_TYPE`, ``MULT`` for one of `MULT_FORM_TYPES`,
        None otherwise.
    """
    if form_type is None:
        return None
    form = parse_form_type(form_type)[0]
    if form == STRING_SEARCH_FORM_TYPE:
        return SearchRole.STRING
    if form in MULT_FORM_TYPES:
        return SearchRole.MULT
    return None


def column_class(column: Column) -> ColumnClass | None:
    """Return a column's class in the application layout.

    Parameters:
        column: The column.

    Returns:
        ``mult_id`` for a text column of a mult field; ``c_upper`` for any other text
        column limited to ASCII or of a string-search field; ``icu_level1`` for any
        other text column; ``timestamptz`` for a date-and-time column; None for any
        other kind, which no class types.
    """
    if column.kind is ValueKind.TEXT:
        if column.search_role is SearchRole.MULT:
            return ColumnClass.MULT_ID
        if column.ascii_only or column.search_role is SearchRole.STRING:
            return ColumnClass.C_UPPER
        return ColumnClass.ICU_LEVEL1
    if column.kind is ValueKind.DATETIME:
        return ColumnClass.TIMESTAMPTZ
    return None


def integer_type(table: str, column: Column) -> str:
    """Return an integer column's type.

    Parameters:
        table: The table's name.
        column: The column, an integer.

    Returns:
        Its `WIDENED_INTEGER_COLUMNS` type if it has one, else its width's
        (`INTEGER_TYPE_BY_WIDTH`).

    Raises:
        LayoutModelError: If the column is not an integer.
    """
    if column.kind is not ValueKind.INTEGER or column.width is None:
        raise LayoutModelError(f'{table}.{column.name} is not an integer')
    widened = WIDENED_INTEGER_COLUMNS.get((table, column.name))
    return widened if widened is not None else INTEGER_TYPE_BY_WIDTH[column.width]


def text_type(column: Column) -> str:
    """Return a text column's type, without its collation.

    Parameters:
        column: The column, text.

    Returns:
        ``varchar(N)`` for a column with a largest length, ``text`` otherwise.
    """
    return 'text' if column.length is None else f'varchar({column.length})'


def base_type(table: str, column: Column, *, zoned: bool) -> str:
    """Return the type a column's kind maps to, without a class's conversion or a collation.

    Parameters:
        table: The table's name.
        column: The column.
        zoned: Whether a date and time keeps a zone.

    Returns:
        The type (see the module's description); for an enum, its type's name, which a
        statement qualifies by the schema.
    """
    kind = column.kind
    if kind is ValueKind.INTEGER:
        return integer_type(table, column)
    if kind is ValueKind.REAL:
        assert column.width is not None
        return REAL_TYPE_BY_WIDTH[column.width]
    if kind is ValueKind.DECIMAL:
        assert column.digits is not None
        precision, scale = column.digits
        return f'numeric({precision},{scale})'
    if kind is ValueKind.TEXT:
        return text_type(column)
    if kind is ValueKind.ENUM:
        return enum_type_name(table, column.name)
    if kind is ValueKind.BINARY:
        return 'bytea'
    if kind is ValueKind.DATETIME:
        zone = 'with' if zoned else 'without'
        return f'timestamp({column.fraction_digits}) {zone} time zone'
    if kind is ValueKind.DATE:
        return 'date'
    return 'jsonb'


def default_literal(table: str, column: Column) -> str | None:
    """Return a column's default as the literal a ``DEFAULT`` clause writes, or None.

    Parameters:
        table: The table's name, for the error.
        column: The column.

    Returns:
        None for a column without a default or an identity; the integer for an integer;
        the shortest exact form of the number for a floating-point one; a quoted literal
        for text, an enum, a decimal, a date and a date and time.

    Raises:
        LayoutModelError: For a default on a binary or JSON column, which no rule writes;
            for an integer's default that is not an integer, or a floating-point one's
            that is not a finite number, naming the value.
    """
    default = column.default
    if default is None or column.identity:
        return None
    kind = column.kind
    if kind is ValueKind.INTEGER:
        try:
            return str(int(default))
        except ValueError:
            raise LayoutModelError(
                f'{table}.{column.name}: the default {default!r} is not an integer'
            ) from None
    if kind is ValueKind.REAL:
        try:
            number = float(default)
        except ValueError:
            number = math.nan
        if not math.isfinite(number):
            raise LayoutModelError(
                f'{table}.{column.name}: the default {default!r} is not a finite number'
            )
        return repr(number)
    if kind in (
        ValueKind.TEXT,
        ValueKind.ENUM,
        ValueKind.DATETIME,
        ValueKind.DATE,
        ValueKind.DECIMAL,
    ):
        return quote_literal(default)
    raise LayoutModelError(f'{table}.{column.name}: no rule writes a default for {kind.value}')
