"""The text profile a load reads: its JSON form, its lookups and its refusals."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from benchmarks.brand_copy._text_profile import ColumnOrder, ColumnProfile, TextProfile

if TYPE_CHECKING:
    from pathlib import Path

#: A profile of one table, in its JSON form.
PROFILE_JSON = {
    'schema': 'bench_x',
    'tables': {
        't': {
            'id': {'order': 'not_text', 'nullable': False},
            'name': {'order': 'upper', 'nullable': True},
            'code': {'order': 'bytes', 'nullable': False},
        },
    },
}


def test_a_profile_reads_its_json_form() -> None:
    """Columns match without regard to case; tables match exactly."""
    profile = TextProfile.from_json(json.dumps(PROFILE_JSON))
    assert profile.schema == 'bench_x'
    assert profile.column('t', 'NAME') == ColumnProfile(ColumnOrder.UPPER, nullable=True)
    assert profile.column('t', 'code') == ColumnProfile(ColumnOrder.BYTES, nullable=False)


@pytest.mark.parametrize(('table', 'column'), [('T', 'name'), ('t', 'other')])
def test_a_profile_does_not_know_an_unlisted_table_or_column(table: str, column: str) -> None:
    """An unlisted table has no columns, and an unlisted column no profile."""
    assert TextProfile.from_json(json.dumps(PROFILE_JSON)).column(table, column) is None


def test_a_profile_loads_from_a_file(tmp_path: Path) -> None:
    """`TextProfile.load` reads the same form from disk."""
    path = tmp_path / 'profile.json'
    path.write_text(json.dumps(PROFILE_JSON), encoding='utf-8')
    assert TextProfile.load(path) == TextProfile.from_json(json.dumps(PROFILE_JSON))


@pytest.mark.parametrize(
    ('data', 'message'),
    [
        ([], '"schema" must be a string'),
        ({'schema': '', 'tables': {}}, 'non-empty "schema"'),
        ({'schema': 's'}, '"tables" object'),
        ({'schema': 's', 'tables': {'t': []}}, "table 't' must be an object"),
        ({'schema': 's', 'tables': {'t': {'c': 'upper'}}}, r'bad entry for t\.c'),
        (
            {'schema': 's', 'tables': {'t': {'c': {'order': 'lower', 'nullable': True}}}},
            r'bad entry for t\.c',
        ),
        ({'schema': 's', 'tables': {'t': {'c': {'order': [], 'nullable': True}}}}, r't\.c'),
        ({'schema': 's', 'tables': {'t': {'c': {'order': 'bytes'}}}}, r'bad entry for t\.c'),
    ],
    ids=[
        'not-an-object',
        'empty-schema',
        'no-tables',
        'table-not-an-object',
        'column-not-an-object',
        'unknown-order',
        'order-not-a-name',
        'no-nullability',
    ],
)
def test_a_malformed_profile_is_rejected(data: object, message: str) -> None:
    """The message names what is wrong."""
    with pytest.raises(ValueError, match=message):
        TextProfile.from_json(json.dumps(data))
