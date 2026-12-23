"""Measure the text profile: how each column's MySQL order is reproduced under ``COLLATE "C"``.

The profile (`benchmarks.pg_dialect.TextProfile`'s JSON form) lists every column of
every table and view with its order class and nullability. A text column's class is
measured on the MySQL server: its distinct values are read in MySQL's own order and
checked, by their UTF-8 bytes, to rise strictly (`OrderCheck`). Strictly, because two
values equal under the collation but different in bytes are a tie MySQL breaks by the
next sort key and byte order does not, so the count of distinct values under the
collation must also equal the count of distinct byte strings. Where both hold, byte order
is MySQL's order (``bytes``). Where not, an ``ascii_general_ci`` column sorts as MySQL
does by ``upper(column)`` if the same check passes on the upper-cased values (``upper``);
any other column has no equivalent (``differs``). A text column with no value other
than NULL, in an empty table or not, gives nothing to check and is ``unmeasured``. An
``enum`` column is ``enum``: the copy makes it a PostgreSQL enum type of the same members
in the same order, which sorts by member position as MySQL's ``ORDER BY`` does, though
MySQL compares it by its string elsewhere (`benchmarks.pg_dialect.ColumnOrder`). A JSON
column is ``differs``: the two servers order JSON values by different rules. Every other
column is ``not_text``. A view's column takes the class of the column of that name in
the table the view reads, which the copy carries only as plain columns under their own
names (`benchmarks.brand_copy._pg_layout.described_view`).

The order is measured on the source schema, not on the dump's files, so each of the
source's tables must still hold as many rows as the dump wrote of it
(`require_dumped_rows`): a source in which any table's row count differs from the dump's
is refused before anything is measured. A change that keeps every count is not seen.

A second file of facts records what explains each class, and the answers to the plan's
open questions: per text column its character set and collation and which kinds of
character its stored values hold; each unsigned integer column's largest value; and
each unique key on text whose values include two that differ only by case or accents.
"""

from __future__ import annotations

import contextlib
import json
import unicodedata
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

import MySQLdb.cursors

from benchmarks.bench_server import query, quote_identifier
from benchmarks.brand_copy._definition import CopyError
from benchmarks.brand_copy._dump import rows_file
from benchmarks.brand_copy._pg_layout import described_column
from benchmarks.brand_copy._values import unescape_field
from benchmarks.pg_dialect import ColumnOrder
from opus_import.importdb.pg_layout.column_types import integer_type

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path

    from benchmarks.bench_server import MysqlServer
    from benchmarks.brand_copy._definition import Column, SchemaDefinition, Table

#: The profile's file name in a dump directory, unless another is given.
PROFILE_FILE = 'text_profile.json'

#: The facts file's name in a dump directory.
FACTS_FILE = 'text_profile_facts.json'

#: The characters between ``Z`` and ``a``, which ``ascii_general_ci`` sorts after every
#: letter and byte order sorts before the lower-case ones.
BETWEEN_Z_AND_A = frozenset('[\\]^_`')

#: Upper-casing as PostgreSQL's ``upper()`` does under ``COLLATE "C"``: ASCII letters only.
_ASCII_UPPER = str.maketrans('abcdefghijklmnopqrstuvwxyz', 'ABCDEFGHIJKLMNOPQRSTUVWXYZ')

#: The collations whose order ``upper()`` may reproduce.
_UPPER_COLLATION_PREFIX = 'ascii_general_ci'

#: The collations that ignore trailing spaces when comparing (PAD SPACE).
_PAD_SPACE_CHARSET = 'ascii'

#: Distinct values fetched at a time.
_FETCH_ROWS = 10_000


def ascii_upper(text: str) -> str:
    """Upper-case the ASCII letters of a text, as ``upper()`` does under ``COLLATE "C"``.

    Parameters:
        text: The text.

    Returns:
        The text with ``a`` to ``z`` upper-cased and everything else kept.
    """
    return text.translate(_ASCII_UPPER)


@dataclass
class OrderCheck:
    """What the order measurement found for one text column.

    Attributes:
        distinct: Distinct non-NULL values under the column's collation.
        distinct_bytes: Distinct non-NULL values as byte strings.
        distinct_upper_bytes: Distinct non-NULL values once ASCII-upper-cased, as bytes.
        bytes_rise: Whether the values' bytes rise strictly in MySQL's order.
        upper_rise: Whether the upper-cased values' bytes rise strictly in that order.
        long_prefix_tie: Whether two neighbors in MySQL's order share their first
            ``max_sort_length`` bytes, past which MySQL does not sort.
    """

    distinct: int = 0
    distinct_bytes: int = 0
    distinct_upper_bytes: int = 0
    bytes_rise: bool = True
    upper_rise: bool = True
    long_prefix_tie: bool = False

    def add_in_order(self, values: Iterable[str], max_sort_length: int) -> None:
        """Check values that arrive in MySQL's order.

        Parameters:
            values: The distinct values, in MySQL's ``ORDER BY`` order.
            max_sort_length: The server's ``max_sort_length``.
        """
        previous: bytes | None = None
        previous_upper: bytes | None = None
        for value in values:
            raw = value.encode('utf-8')
            upper = ascii_upper(value).encode('utf-8')
            if previous is not None and previous_upper is not None:
                self.bytes_rise = self.bytes_rise and raw > previous
                self.upper_rise = self.upper_rise and upper > previous_upper
                if raw[:max_sort_length] == previous[:max_sort_length]:
                    self.long_prefix_tie = True
            previous, previous_upper = raw, upper

    def order(self, collation: str | None) -> ColumnOrder:
        """Return the column's class.

        Parameters:
            collation: The column's MySQL collation.

        Returns:
            ``unmeasured`` when no value was counted, else ``bytes``, ``upper`` or
            ``differs``, as the module describes.
        """
        if self.distinct == 0:
            return ColumnOrder.UNMEASURED
        if self.long_prefix_tie:
            return ColumnOrder.DIFFERS
        if self.bytes_rise and self.distinct == self.distinct_bytes:
            return ColumnOrder.BYTES
        if (
            collation is not None
            and collation.startswith(_UPPER_COLLATION_PREFIX)
            and self.upper_rise
            and self.distinct == self.distinct_upper_bytes
        ):
            return ColumnOrder.UPPER
        return ColumnOrder.DIFFERS


def measure_order(
    connection: Any, schema: str, table: str, column: str, max_sort_length: int
) -> OrderCheck:
    """Measure one text column's order on the MySQL server.

    Parameters:
        connection: An open connection.
        schema: The source schema.
        table: The table.
        column: The column.
        max_sort_length: The server's ``max_sort_length``.

    Returns:
        The check.
    """
    name = quote_identifier(column)
    source = f'{quote_identifier(schema)}.{quote_identifier(table)}'
    counts = query(
        connection,
        f'SELECT COUNT(DISTINCT {name}), COUNT(DISTINCT CAST({name} AS BINARY)), '  # nosec B608 - quoted identifiers
        f'COUNT(DISTINCT CAST(UPPER({name}) AS BINARY)) FROM {source}',
    )[0]
    check = OrderCheck(
        distinct=int(counts[0]), distinct_bytes=int(counts[1]), distinct_upper_bytes=int(counts[2])
    )

    def values() -> Iterator[str]:
        """Stream the distinct values in MySQL's order."""
        with contextlib.closing(connection.cursor(MySQLdb.cursors.SSCursor)) as cursor:
            cursor.execute(
                f'SELECT DISTINCT {name} FROM {source} WHERE {name} IS NOT NULL ORDER BY {name}'  # nosec B608 - quoted identifiers
            )
            while True:
                batch = cursor.fetchmany(_FETCH_ROWS)
                if len(batch) == 0:
                    return
                for (value,) in batch:
                    yield value.decode('utf-8') if isinstance(value, bytes) else str(value)

    check.add_in_order(values(), max_sort_length)
    return check


@dataclass
class ValueClasses:
    """Which kinds of character a text column's stored values hold.

    Attributes:
        lower: An ASCII lower-case letter.
        upper: An ASCII upper-case letter.
        between_z_and_a: One of `BETWEEN_Z_AND_A`.
        trailing_space: A value ending in a space.
        non_ascii: A character outside ASCII.
        punctuation: The ASCII characters other than letters and digits, sorted.
        longest_bytes: The longest value's UTF-8 bytes.
    """

    lower: bool = False
    upper: bool = False
    between_z_and_a: bool = False
    trailing_space: bool = False
    non_ascii: bool = False
    punctuation: str = ''
    longest_bytes: int = 0

    def add(self, value: str) -> None:
        """Account for one value.

        Parameters:
            value: The value.
        """
        characters = set(value)
        self.lower = self.lower or any('a' <= c <= 'z' for c in characters)
        self.upper = self.upper or any('A' <= c <= 'Z' for c in characters)
        self.between_z_and_a = self.between_z_and_a or not characters.isdisjoint(BETWEEN_Z_AND_A)
        self.trailing_space = self.trailing_space or value.endswith(' ')
        self.non_ascii = self.non_ascii or any(ord(c) > 0x7F for c in characters)
        marks = {c for c in characters if ord(c) <= 0x7F and not c.isalnum()}
        if not marks.issubset(self.punctuation):
            self.punctuation = ''.join(sorted(set(self.punctuation) | marks))
        self.longest_bytes = max(self.longest_bytes, len(value.encode('utf-8')))


def fold(text: str, *, pad_space: bool) -> str:
    """Fold a text the way a case- and accent-insensitive collation compares it.

    Parameters:
        text: The text.
        pad_space: Whether the collation ignores trailing spaces.

    Returns:
        The text decomposed, its combining marks dropped and case-folded, and stripped
        of trailing spaces under a PAD SPACE collation.
    """
    decomposed = unicodedata.normalize('NFKD', text)
    folded = ''.join(c for c in decomposed if not unicodedata.combining(c)).casefold()
    return folded.rstrip(' ') if pad_space else folded


def _unique_text_keys(table: Table) -> list[tuple[str, tuple[str, ...]]]:
    """Return the primary and unique keys of a table that hold a text column."""
    keys: list[tuple[str, tuple[str, ...]]] = [('PRIMARY', table.primary_key)]
    keys += [
        (key.name, tuple(part.column for part in key.parts)) for key in table.keys if key.unique
    ]
    return [
        (name, columns)
        for name, columns in keys
        if any(table.column(column).kind == 'text' for column in columns)
    ]


def _read_rows(path: Path) -> Iterator[list[str]]:
    """Yield a row file's lines split into their written fields."""
    with path.open(encoding='utf-8', newline='\n') as stream:
        for line in stream:
            yield line.removesuffix('\n').split('\t')


def file_facts(
    directory: Path, table: Table
) -> tuple[dict[str, ValueClasses], list[dict[str, Any]]]:
    """Read a table's row file for its text columns' characters and its keys' near-duplicates.

    Parameters:
        directory: The dump directory.
        table: The table.

    Returns:
        Each text column's `ValueClasses`, and for each primary or unique key holding
        text, its name, columns, and how many groups of its values differ only by case or
        accents.
    """
    positions = {column.name: index for index, column in enumerate(table.columns)}
    text_columns = [column for column in table.columns if column.kind == 'text']
    classes = {column.name: ValueClasses() for column in text_columns}
    keys = _unique_text_keys(table)
    groups: list[dict[tuple[Any, ...], set[tuple[Any, ...]]]] = [{} for _ in keys]
    for fields in _read_rows(rows_file(directory, table.name)):
        values = {}
        for column in text_columns:
            value = unescape_field(fields[positions[column.name]])
            values[column.name] = value
            if value is not None:
                classes[column.name].add(value)
        for (_, columns), grouped in zip(keys, groups, strict=True):
            raw = tuple(
                values[name] if name in values else fields[positions[name]] for name in columns
            )
            folded = tuple(
                fold(value, pad_space=table.column(name).charset == _PAD_SPACE_CHARSET)
                if name in values and value is not None
                else value
                for name, value in zip(columns, raw, strict=True)
            )
            grouped.setdefault(folded, set()).add(raw)
    duplicates = [
        {
            'key': name,
            'columns': list(columns),
            'case_or_accent_only_duplicates': sum(1 for raws in grouped.values() if len(raws) > 1),
        }
        for (name, columns), grouped in zip(keys, groups, strict=True)
    ]
    return classes, duplicates


def class_rule(column: Column, classes: ValueClasses) -> str:
    """Return the class the character-class criterion alone would give a column.

    For ``ascii_general_ci``: byte order when no value ends in a space and no value
    holds a lower-case letter, or none holds an upper-case letter or a character between
    ``Z`` and ``a``; ``upper()`` otherwise. Any other collation's order is not judged by
    characters alone.

    Parameters:
        column: The column.
        classes: Its values' characters.

    Returns:
        ``bytes``, ``upper``, or ``not_judged``.
    """
    if column.collation is None or not column.collation.startswith(_UPPER_COLLATION_PREFIX):
        return 'not_judged'
    if not classes.trailing_space and (
        not classes.lower or not (classes.upper or classes.between_z_and_a)
    ):
        return ColumnOrder.BYTES.value
    return ColumnOrder.UPPER.value


def fixed_order(column: Column) -> ColumnOrder:
    """Return the class of a column that is not text, as the module describes.

    Parameters:
        column: The column.

    Returns:
        ``differs`` for JSON, ``enum`` for an enum, ``not_text`` for any other kind.
    """
    if column.kind == 'json':
        return ColumnOrder.DIFFERS
    if column.kind == 'enum':
        return ColumnOrder.ENUM
    return ColumnOrder.NOT_TEXT


@dataclass
class Profile:
    """The text profile and its facts.

    Attributes:
        profile: The JSON form `benchmarks.pg_dialect.TextProfile` reads.
        facts: What explains each class, and the open questions' answers.
    """

    profile: dict[str, Any]
    facts: dict[str, Any]


def require_dumped_rows(connection: Any, definition: SchemaDefinition) -> None:
    """Refuse a source schema whose tables no longer hold the rows the dump wrote of them.

    Parameters:
        connection: An open connection.
        definition: The dump's definition, with each table's row count.

    Raises:
        CopyError: Naming each table whose row count differs, and both counts.
    """
    changed = []
    for table in definition.tables:
        source = f'{quote_identifier(definition.schema)}.{quote_identifier(table.name)}'
        counted = int(query(connection, f'SELECT COUNT(*) FROM {source}')[0][0])  # nosec B608 - quoted identifiers
        if counted != table.rows:
            changed.append(f'{table.name} ({counted} rows, the dump {table.rows})')
    if len(changed) > 0:
        raise CopyError(
            f'schema {definition.schema} no longer holds the rows that were dumped, so the '
            f'order measured on it would not be that of the dump; dump it again: '
            f'{", ".join(changed)}'
        )


def measure_profile(server: MysqlServer, directory: Path, definition: SchemaDefinition) -> Profile:
    """Measure the text profile of a dumped schema.

    Parameters:
        server: The owned MySQL server, running, with the source schema.
        directory: The dump directory.
        definition: Its definition.

    Returns:
        The profile and its facts.

    Raises:
        CopyError: If a table of the source schema holds another number of rows than the
            dump wrote of it (`require_dumped_rows`).
    """
    schema = definition.schema
    tables: dict[str, dict[str, dict[str, Any]]] = {}
    column_facts: dict[str, dict[str, Any]] = {}
    unique_keys: list[dict[str, Any]] = []
    unsigned: dict[str, dict[str, Any]] = {}
    with contextlib.closing(server.connect()) as connection:
        require_dumped_rows(connection, definition)
        max_sort_length = int(query(connection, 'SELECT @@max_sort_length')[0][0])
        for table in definition.tables:
            classes, duplicates = file_facts(directory, table)
            unique_keys += [{'table': table.name, **entry} for entry in duplicates]
            entries = {}
            for column in table.columns:
                if column.kind == 'text':
                    check = measure_order(
                        connection, schema, table.name, column.name, max_sort_length
                    )
                    order = check.order(column.collation)
                    column_facts[f'{table.name}.{column.name}'] = {
                        'mysql_type': column.column_type,
                        'charset': column.charset,
                        'collation': column.collation,
                        'order': order.value,
                        'character_class_rule': class_rule(column, classes[column.name]),
                        **asdict(check),
                        **asdict(classes[column.name]),
                    }
                else:
                    order = fixed_order(column)
                if column.unsigned:
                    unsigned[f'{table.name}.{column.name}'] = {
                        'mysql_type': column.column_type,
                        'max': table.integer_maxima.get(column.name),
                        'postgresql_type': integer_type(table.name, described_column(column)),
                    }
                entries[column.name] = {'order': order.value, 'nullable': column.nullable}
            tables[table.name] = entries
    for view in definition.views:
        read = [
            definition.table(name)
            for name in view.reads
            if name in {t.name for t in definition.tables}
        ]
        entries = {}
        for column in view.columns:
            order = ColumnOrder.DIFFERS if column.kind == 'text' else fixed_order(column)
            for source in read:
                if column.name in tables[source.name]:
                    order = ColumnOrder(tables[source.name][column.name]['order'])
                    break
            entries[column.name] = {'order': order.value, 'nullable': column.nullable}
        tables[view.name] = entries
    return Profile(
        profile={'schema': schema, 'tables': tables},
        facts={
            'schema': schema,
            'max_sort_length': max_sort_length,
            'text_columns': column_facts,
            'unsigned_maxima': unsigned,
            'unique_text_keys': unique_keys,
        },
    )


def write_profile(profile: Profile, profile_path: Path, facts_path: Path) -> None:
    """Write the profile and its facts as JSON.

    Parameters:
        profile: The measured profile.
        profile_path: Where the profile goes.
        facts_path: Where the facts go.
    """
    profile_path.write_text(
        json.dumps(profile.profile, indent=1, sort_keys=True) + '\n', encoding='utf-8'
    )
    facts_path.write_text(
        json.dumps(profile.facts, indent=1, sort_keys=True) + '\n', encoding='utf-8'
    )
