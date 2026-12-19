"""Set two schema snapshots side by side and name every difference.

Everything is compared by equality except what a class of
`benchmarks.pg_compare._rules` leaves out or rules on; what each class did is recorded
beside the differences (`Comparison.expected`), so a report says what was not compared by
equality as well as what differed.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from benchmarks.pg_compare._rules import (
    IDENTITY_RESTART,
    NOT_NULL_KIND,
    NOT_NULL_NAMES,
    table_left_out,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from benchmarks.pg_compare._model import (
        ColumnShape,
        SchemaSnapshot,
        SequenceShape,
        TableData,
        TableShape,
    )

#: The fields of a column compared, in the order a difference names them.
COLUMN_FIELDS = ('type', 'collation', 'not_null', 'default', 'identity', 'identity_sequence')


@dataclass(frozen=True)
class Difference:
    """One difference between the two schemas.

    Attributes:
        kind: What differs: ``table``, ``view``, ``columns``, ``column``, ``index``,
            ``constraint``, ``enum``, ``collation``, ``sequence``, ``persistence``,
            ``rows`` or ``values``.
        where: The object: a table, ``table.column``, ``table.index``, a type.
        first: What the first schema has there; None where it has nothing.
        second: What the second has.
    """

    kind: str
    where: str
    first: Any
    second: Any

    def describe(self) -> str:
        """Return the difference as one line of a report."""
        return f'{self.kind} {self.where}: first {self.first!r}, second {self.second!r}'


@dataclass
class Comparison:
    """The outcome of a comparison.

    Attributes:
        differences: Every difference, in the order found.
        expected: What each class of expected difference left out or ruled on, by its
            key: one line per object.
    """

    differences: list[Difference] = field(default_factory=list)
    expected: dict[str, list[str]] = field(default_factory=dict)

    def note(self, key: str, line: str) -> None:
        """Record what a class of expected difference did."""
        self.expected.setdefault(key, []).append(line)

    @property
    def equal(self) -> bool:
        """Whether no difference was found."""
        return len(self.differences) == 0


def _keyed(
    comparison: Comparison,
    kind: str,
    prefix: str,
    first: Mapping[str, Any],
    second: Mapping[str, Any],
) -> list[str]:
    """Name what one side has and the other lacks, and return the names both have."""
    for name in sorted(set(first) - set(second)):
        comparison.differences.append(Difference(kind, f'{prefix}{name}', first[name], None))
    for name in sorted(set(second) - set(first)):
        comparison.differences.append(Difference(kind, f'{prefix}{name}', None, second[name]))
    return sorted(set(first) & set(second))


def _columns(
    comparison: Comparison,
    where: str,
    first: Sequence[ColumnShape],
    second: Sequence[ColumnShape],
) -> None:
    """Compare two relations' columns: their order, then each column's fields."""
    first_names = [column.name for column in first]
    second_names = [column.name for column in second]
    if first_names != second_names:
        comparison.differences.append(Difference('columns', where, first_names, second_names))
    by_name = {column.name: column for column in second}
    for column in first:
        if column.name not in by_name:
            continue
        other = by_name[column.name]
        for name in COLUMN_FIELDS:
            mine, theirs = getattr(column, name), getattr(other, name)
            if mine != theirs:
                comparison.differences.append(
                    Difference('column', f'{where}.{column.name} {name}', mine, theirs)
                )


def _table(comparison: Comparison, name: str, first: TableShape, second: TableShape) -> None:
    """Compare one table's columns, persistence, indexes and constraints."""
    _columns(comparison, name, first.columns, second.columns)
    if first.persistence != second.persistence:
        comparison.differences.append(
            Difference('persistence', name, first.persistence, second.persistence)
        )
    for index in _keyed(comparison, 'index', f'{name}.', first.indexes, second.indexes):
        if first.indexes[index] != second.indexes[index]:
            comparison.differences.append(
                Difference(
                    'index',
                    f'{name}.{index}',
                    dataclasses.asdict(first.indexes[index]),
                    dataclasses.asdict(second.indexes[index]),
                )
            )
    named = []
    for side in (first, second):
        kept = {}
        for constraint, shape in side.constraints.items():
            if shape.kind == NOT_NULL_KIND:
                comparison.note(NOT_NULL_NAMES.key, f'{name}.{constraint}')
            else:
                kept[constraint] = shape
        named.append(kept)
    for constraint in _keyed(comparison, 'constraint', f'{name}.', named[0], named[1]):
        if named[0][constraint] != named[1][constraint]:
            comparison.differences.append(
                Difference(
                    'constraint',
                    f'{name}.{constraint}',
                    dataclasses.asdict(named[0][constraint]),
                    dataclasses.asdict(named[1][constraint]),
                )
            )


def _restart_problem(sequence: SequenceShape, data: Mapping[str, TableData]) -> str | None:
    """Say why an identity's next value is not past the largest id, or None when it is.

    Parameters:
        sequence: The identity's sequence, with its owner.
        data: The schema's table figures.

    Returns:
        The problem, or None.
    """
    assert sequence.owner is not None
    table, column = sequence.owner.split('.', 1)
    if table not in data:
        return None
    largest = data[table].largest_ids.get(column)
    if largest is None or sequence.next_value > largest:
        return None
    return f'next value {sequence.next_value} is not past the largest id, {largest}'


def _sequences(comparison: Comparison, first: SchemaSnapshot, second: SchemaSnapshot) -> None:
    """Compare the sequences: their definitions, and an identity's next value by its rule."""
    mine, theirs = (
        {
            name: sequence
            for name, sequence in snapshot.sequences.items()
            if sequence.owner is None or table_left_out(sequence.owner.split('.')[0]) is None
        }
        for snapshot in (first, second)
    )
    for name in _keyed(comparison, 'sequence', '', mine, theirs):
        left, right = mine[name], theirs[name]
        if left.owner is None:
            if left != right:
                comparison.differences.append(
                    Difference(
                        'sequence', name, dataclasses.asdict(left), dataclasses.asdict(right)
                    )
                )
            continue
        if dataclasses.replace(left, next_value=0) != dataclasses.replace(right, next_value=0):
            comparison.differences.append(
                Difference(
                    'sequence',
                    name,
                    dataclasses.asdict(dataclasses.replace(left, next_value=0)),
                    dataclasses.asdict(dataclasses.replace(right, next_value=0)),
                )
            )
        problems = [
            _restart_problem(sequence, snapshot.data)
            for sequence, snapshot in ((left, first), (right, second))
        ]
        if problems != [None, None]:
            comparison.differences.append(Difference('sequence', f'{name} restart', *problems))
        comparison.note(
            IDENTITY_RESTART.key,
            f'{name}: next value {left.next_value} and {right.next_value}',
        )


def _data(comparison: Comparison, first: SchemaSnapshot, second: SchemaSnapshot) -> None:
    """Compare the tables' rows: counts, row digests, then each column's figures."""
    for name in sorted(set(first.data) & set(second.data)):
        left, right = first.data[name], second.data[name]
        if left.rows != right.rows:
            comparison.differences.append(Difference('rows', name, left.rows, right.rows))
        if left.digest != right.digest:
            comparison.differences.append(
                Difference('rows', f'{name} digest', left.digest, right.digest)
            )
        for column in sorted(set(left.columns) & set(right.columns)):
            if left.columns[column] != right.columns[column]:
                comparison.differences.append(
                    Difference(
                        'values',
                        f'{name}.{column}',
                        dataclasses.asdict(left.columns[column]),
                        dataclasses.asdict(right.columns[column]),
                    )
                )


def _compared[Shape](
    comparison: Comparison, schema: str, kind: str, relations: Mapping[str, Shape]
) -> dict[str, Shape]:
    """Return the relations compared, noting each a class of expected difference leaves out."""
    kept = {}
    for name, shape in relations.items():
        left_out = table_left_out(name)
        if left_out is None:
            kept[name] = shape
        else:
            comparison.note(left_out.key, f'{schema}: {kind} {name}')
    return kept


def compare_snapshots(first: SchemaSnapshot, second: SchemaSnapshot) -> Comparison:
    """Compare two schemas' snapshots.

    Parameters:
        first: The first schema's, such as a copy's.
        second: The second's, such as a direct import's.

    Returns:
        Every difference outside the classes of expected difference, and what each class
        left out or ruled on.
    """
    comparison = Comparison()
    first_tables = _compared(comparison, first.schema, 'table', first.tables)
    second_tables = _compared(comparison, second.schema, 'table', second.tables)
    first_views = _compared(comparison, first.schema, 'view', first.views)
    second_views = _compared(comparison, second.schema, 'view', second.views)
    for name in _keyed(comparison, 'table', '', first_tables, second_tables):
        _table(comparison, name, first_tables[name], second_tables[name])
    for name in _keyed(comparison, 'view', '', first_views, second_views):
        left, right = first_views[name], second_views[name]
        _columns(comparison, name, left.columns, right.columns)
        if (left.definition, left.options) != (right.definition, right.options):
            comparison.differences.append(
                Difference(
                    'view',
                    name,
                    {'definition': left.definition, 'options': list(left.options)},
                    {'definition': right.definition, 'options': list(right.options)},
                )
            )
    for name in _keyed(comparison, 'enum', '', first.enums, second.enums):
        if first.enums[name] != second.enums[name]:
            comparison.differences.append(
                Difference('enum', name, list(first.enums[name]), list(second.enums[name]))
            )
    for name in _keyed(comparison, 'collation', '', first.collations, second.collations):
        if first.collations[name] != second.collations[name]:
            comparison.differences.append(
                Difference('collation', name, first.collations[name], second.collations[name])
            )
    _sequences(comparison, first, second)
    _data(comparison, first, second)
    return comparison
