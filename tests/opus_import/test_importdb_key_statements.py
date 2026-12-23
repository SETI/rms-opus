"""The statements the MySQL brand adds a table's keys with, for every packaged table schema.

`ImportDBMySQL.add_keys_statements` decides which keys share an ``ALTER TABLE``. What is
worth pinning is that it decides as `_step_grouping` below does: each key's estimate read
in key order, the keys taken in order into one statement until the next would take the
statement past the space budget, every statement labeled with its keys' descriptions,
its space the sum of its keys' estimates and its sort the largest. Every packaged schema
is tried with its declared keys and, for an observation or mult table, the keys
finalization adds, under no budget and under budgets that split nothing, some and all.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from importlib.resources import files
from typing import Any

import pytest

from opus_import.importdb.index_build import IndexStatement, key_label
from opus_import.importdb.settings import ConnectionSettings
from opus_import.importdb.super import ImportDBSuper
from opus_import.table_keys import (
    TableKey,
    add_secondary_indexes,
    declared_keys,
    is_key_filtered_table,
)

MySQLdb = pytest.importorskip('MySQLdb')

from opus_import.importdb.mysql import ImportDBMySQL  # noqa: E402 - follows the skip

#: The space budgets each table's keys are grouped under: none, one no key fits, one
#: that splits some tables' keys, and one every table's keys fit together.
_BUDGETS = (None, 1, 8_000_000, 10**12)


class _RecordingDB(ImportDBMySQL):
    """A MySQL brand that answers each row count and records every query it is asked."""

    def __init__(self) -> None:
        # Deliberately skips ImportDBMySQL.__init__, which connects to a server.
        ImportDBSuper.__init__(self, ConnectionSettings('host', 'db', 'schema', 'u', 'p'))
        self.asked: list[tuple[str, str, list[Any]]] = []
        self._table_names = set()
        self.default_engine = 'INNODB'

    def _execute_and_fetchall(
        self, cmd: str, failure: str, param_list: Any = None
    ) -> list[tuple[Any, ...]]:
        self.asked.append((cmd, failure, list(param_list or [])))
        # A row count that differs by table, so the estimates do.
        return [(1000 * len(param_list[1]),)]


def _packaged_schemas() -> list[tuple[str, list[dict[str, Any]]]]:
    """Return every packaged table schema, under the table names it is created as."""
    schemas = []
    for entry in sorted(
        (files('opus_import') / 'table_schemas').iterdir(), key=lambda entry: entry.name
    ):
        if not entry.name.endswith('.json'):
            continue
        text = entry.read_text(encoding='utf-8')
        if not isinstance(json.loads(text), list):
            continue
        stem = entry.name.removesuffix('.json')
        schemas.append((stem, json.loads(text)))
        if stem == 'mult':
            schemas.append(('mult_obs_general_planet_id', json.loads(text)))
        if stem == 'obs_surface_geometry_target':
            filled = text.replace('<TARGET>', 'Saturn').replace('<SLUGTARGET>', 'saturn')
            schemas.append(('obs_surface_geometry__saturn', json.loads(filled)))
    return schemas


def _cases() -> list[tuple[str, list[dict[str, Any]], list[TableKey]]]:
    """Return each table with each set of its plain keys to add."""
    cases = []
    for table_name, schema in _packaged_schemas():
        declared = [key for key in declared_keys(schema) if key.kind != 'foreign']
        if declared:
            cases.append((table_name, schema, declared))
        if is_key_filtered_table(table_name):
            secondary = [
                key for key in add_secondary_indexes(table_name, schema) if key.kind != 'foreign'
            ]
            if secondary:
                cases.append((table_name, schema, secondary))
    return cases


_CASES = _cases()


def _step_grouping(
    db: ImportDBMySQL,
    table_name: str,
    schema: Sequence[dict[str, Any]],
    keys: Sequence[TableKey],
    space_budget: int | None,
) -> list[IndexStatement]:
    """Group a table's plain keys into statements, read from the brand's estimate and text.

    Parameters:
        db: The brand, for each key's estimate and the statement's text.
        table_name: The table.
        schema: Its schema.
        keys: The keys, none of them foreign.
        space_budget: The budget, or None.

    Returns:
        The statements.
    """
    sized = [(key, db.key_space_bytes(table_name, schema, key)) for key in keys]
    groups: list[list[tuple[TableKey, int]]] = []
    for key, space in sized:
        if (
            groups
            and space_budget is not None
            and sum(s for _, s in groups[-1]) + space > space_budget
        ):
            groups.append([])
        if not groups:
            groups.append([])
        groups[-1].append((key, space))
    return [
        IndexStatement(
            sql=db.add_keys_statement(table_name, [key for key, _ in group]),
            label='+'.join(key.describe() for key, _ in group),
            space_bytes=sum(space for _, space in group),
            sort_bytes=max(space for _, space in group),
            key_count=len(group),
        )
        for group in groups
    ]


def test_every_schema_gives_keys_to_group() -> None:
    """The cases reach tables of both kinds, and some keys are grouped under a budget."""
    assert any(is_key_filtered_table(name) for name, _, _ in _CASES)
    assert any(not is_key_filtered_table(name) for name, _, _ in _CASES)
    assert any(len(keys) > 1 for _, _, keys in _CASES)


@pytest.mark.parametrize('space_budget', _BUDGETS)
@pytest.mark.parametrize(
    ('table_name', 'schema', 'keys'), _CASES, ids=[f'{name}-{len(k)}' for name, _, k in _CASES]
)
def test_the_brand_groups_keys_as_the_step_did(
    table_name: str,
    schema: list[dict[str, Any]],
    keys: list[TableKey],
    space_budget: int | None,
) -> None:
    """Statement for statement, label for label, and the same estimates read in order."""
    brand, step = _RecordingDB(), _RecordingDB()

    assert brand.add_keys_statements(table_name, schema, keys, space_budget) == _step_grouping(
        step, table_name, schema, keys, space_budget
    )
    assert brand.asked == step.asked


def test_a_label_names_each_key_in_order() -> None:
    """The label every brand gives a statement: its keys' descriptions joined by ``+``."""
    keys = [TableKey('key', ('a',)), TableKey('unique', ('b', 'c'))]

    assert key_label(keys) == '+'.join(key.describe() for key in keys)
