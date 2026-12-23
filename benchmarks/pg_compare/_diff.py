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
    COPY_RECORD,
    IDENTITY_RESTART,
    NOT_NULL_NAMES,
    SCHEMA_COMMENT,
    copy_record,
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
        ViewShape,
    )

#: The fields of a column compared, in the order a difference names them.
COLUMN_FIELDS = (
    'type',
    'collation',
    'not_null',
    'default',
    'identity',
    'identity_sequence',
    'statistics',
    'storage',
    'compression',
    'options',
    'privileges',
    'local',
    'inherited',
)

#: The fields of a table compared one by one, in the order a difference names them.
TABLE_FIELDS = (
    'persistence',
    'kind',
    'options',
    'access_method',
    'tablespace',
    'replica_identity',
    'row_security',
    'force_row_security',
    'of_type',
    'inherits',
    'partition_key',
    'partition_bound',
    'owner_role',
    'privileges',
)

#: The fields of a view compared one by one, beside its definition and options.
VIEW_FIELDS = ('owner_role', 'privileges')

#: The objects of a table compared by name: the field holding them, and the kind of
#: difference that names one.
TABLE_OBJECTS = (
    ('indexes', 'index'),
    ('triggers', 'trigger'),
    ('rules', 'rule'),
    ('policies', 'policy'),
    ('statistics', 'statistics'),
)


@dataclass(frozen=True)
class Difference:
    """One difference between the two schemas.

    Attributes:
        kind: What differs: ``table``, ``view``, ``columns``, ``column``, ``index``,
            ``constraint``, ``not_null``, ``trigger``, ``rule``, ``policy``,
            ``statistics``, ``enum``, ``collation``, ``sequence``, ``schema``,
            ``comment``, ``security_label``, ``object``, ``rows`` or ``values``.
        where: The object: a table, ``table.column``, ``table.index``, a type, a
            comment's object; a field compared one by one follows it after a space.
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


def _fields(
    comparison: Comparison, kind: str, where: str, first: Any, second: Any, names: Sequence[str]
) -> None:
    """Compare two shapes field by field, naming each field that differs."""
    for name in names:
        mine, theirs = getattr(first, name), getattr(second, name)
        if mine != theirs:
            comparison.differences.append(Difference(kind, f'{where} {name}', mine, theirs))


def _shapes(
    comparison: Comparison,
    kind: str,
    prefix: str,
    first: Mapping[str, Any],
    second: Mapping[str, Any],
) -> None:
    """Compare two mappings of shapes by name: what one lacks, and each that differs."""
    for name in _keyed(comparison, kind, prefix, first, second):
        if first[name] != second[name]:
            comparison.differences.append(
                Difference(
                    kind,
                    f'{prefix}{name}',
                    _plain(first[name]),
                    _plain(second[name]),
                )
            )


def _plain(value: Any) -> Any:
    """Return a shape as plain data for a report, anything else as it is."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    return value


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
        if column.name in by_name:
            _fields(
                comparison,
                'column',
                f'{where}.{column.name}',
                column,
                by_name[column.name],
                COLUMN_FIELDS,
            )


def _table(comparison: Comparison, name: str, first: TableShape, second: TableShape) -> None:
    """Compare one table: its columns, its own fields, and every object hanging off it."""
    _columns(comparison, name, first.columns, second.columns)
    _fields(comparison, 'table', name, first, second, TABLE_FIELDS)
    for attribute, kind in TABLE_OBJECTS:
        _shapes(comparison, kind, f'{name}.', getattr(first, attribute), getattr(second, attribute))
    _shapes(comparison, 'constraint', f'{name}.', first.constraints, second.constraints)
    _shapes(comparison, 'not_null', f'{name}.', first.not_null, second.not_null)
    for side in (first, second):
        for constraint in side.not_null_names.values():
            comparison.note(NOT_NULL_NAMES.key, f'{name}.{constraint}')


def _view(comparison: Comparison, name: str, first: ViewShape, second: ViewShape) -> None:
    """Compare one view: its columns, definition and options, fields, triggers and rules."""
    _columns(comparison, name, first.columns, second.columns)
    if (first.definition, first.options) != (second.definition, second.options):
        comparison.differences.append(
            Difference(
                'view',
                name,
                {'definition': first.definition, 'options': list(first.options)},
                {'definition': second.definition, 'options': list(second.options)},
            )
        )
    _fields(comparison, 'view', name, first, second, VIEW_FIELDS)
    _shapes(comparison, 'trigger', f'{name}.', first.triggers, second.triggers)
    _shapes(comparison, 'rule', f'{name}.', first.rules, second.rules)


def _comments(comparison: Comparison, snapshot: SchemaSnapshot) -> dict[str, str]:
    """Return a side's comments compared, its schema's own left out if it is a copy's
    completion record (`COPY_RECORD`), which is noted with the side's schema."""
    comments = dict(snapshot.comments)
    record = copy_record(comments.get(SCHEMA_COMMENT))
    if record is not None:
        del comments[SCHEMA_COMMENT]
        comparison.note(
            COPY_RECORD.key,
            f'{snapshot.schema}: its comment is the completion record of a load that finished '
            f'{record.get("finished")}',
        )
    return comments


def _schema(comparison: Comparison, first: SchemaSnapshot, second: SchemaSnapshot) -> None:
    """Compare what belongs to the schema as a whole: its owner and privileges, every
    comment and security label, and every object not compared field by field."""
    _fields(comparison, 'schema', 'schema', first, second, ('owner_role', 'privileges'))
    _shapes(comparison, 'comment', '', _comments(comparison, first), _comments(comparison, second))
    _shapes(comparison, 'security_label', '', first.security_labels, second.security_labels)
    _shapes(comparison, 'object', '', first.objects, second.objects)


def _restart_problem(sequence: SequenceShape, data: Mapping[str, TableData]) -> str | None:
    """Say why an identity's next value is not past the largest id, or None when it is.

    Parameters:
        sequence: The identity's sequence (`_draws_identity`), with its owner.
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


def _draws_identity(name: str, sequence: SequenceShape, snapshot: SchemaSnapshot) -> bool:
    """Return whether a sequence is the one an identity column of its owner draws from.

    A sequence a column owns by ``OWNED BY``, as a ``serial`` column's is, is no identity's.

    Parameters:
        name: The sequence's name.
        sequence: The sequence.
        snapshot: The schema's snapshot.

    Returns:
        True when the column that owns it is an identity whose sequence it is.
    """
    if sequence.owner is None:
        return False
    table, column = sequence.owner.split('.', 1)
    shape = snapshot.tables.get(table)
    return shape is not None and any(
        item.name == column and item.identity_sequence == name for item in shape.columns
    )


def _sequences(comparison: Comparison, first: SchemaSnapshot, second: SchemaSnapshot) -> None:
    """Compare the sequences: their definitions, and an identity's next value by its rule.

    The rule (`IDENTITY_RESTART`) applies where the sequence is an identity's on both
    sides; every other sequence, its next value included, is compared by equality.
    """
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
        if not (_draws_identity(name, left, first) and _draws_identity(name, right, second)):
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

    Raises:
        ValueError: If a table both hold had its rows read in one snapshot alone, as when
            one was read without its rows: its rows would be compared with nothing.
    """
    comparison = Comparison()
    first_tables = _compared(comparison, first.schema, 'table', first.tables)
    second_tables = _compared(comparison, second.schema, 'table', second.tables)
    one_sided = sorted(
        name
        for name in set(first_tables) & set(second_tables)
        if (name in first.data) != (name in second.data)
    )
    if len(one_sided) > 0:
        raise ValueError(
            f'the rows of {", ".join(one_sided)} were read in one snapshot alone: read both '
            'with their rows or both without'
        )
    first_views = _compared(comparison, first.schema, 'view', first.views)
    second_views = _compared(comparison, second.schema, 'view', second.views)
    for name in _keyed(comparison, 'table', '', first_tables, second_tables):
        _table(comparison, name, first_tables[name], second_tables[name])
    for name in _keyed(comparison, 'view', '', first_views, second_views):
        _view(comparison, name, first_views[name], second_views[name])
    for name in _keyed(comparison, 'enum', '', first.enums, second.enums):
        if first.enums[name] != second.enums[name]:
            comparison.differences.append(
                Difference('enum', name, list(first.enums[name]), list(second.enums[name]))
            )
    _shapes(comparison, 'collation', '', first.collations, second.collations)
    _schema(comparison, first, second)
    _sequences(comparison, first, second)
    _data(comparison, first, second)
    return comparison
