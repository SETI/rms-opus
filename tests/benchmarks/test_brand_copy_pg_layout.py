"""The copy's layout and the import's are one: a MySQL catalog and the schema files agree.

Each catalog here is what ``information_schema`` holds for the table once the import has
made it on MySQL, as a dump records it: MySQL's own key names, the index MySQL adds for
a foreign key no key leads, and each ``CONSTRAINT ... UNIQUE`` entry as a unique key.
"""

from __future__ import annotations

import collections
import json
from typing import Any

from benchmarks.brand_copy._definition import (
    Column,
    ForeignKey,
    Key,
    KeyPart,
    SchemaDefinition,
    Table,
)
from benchmarks.brand_copy._pg_layout import copy_layout, index_labels
from benchmarks.brand_copy._text_profile import TextProfile
from opus_import import import_util
from opus_import.importdb.pg_layout.layout import SchemaLayout, TableLayout
from opus_import.importdb.pg_layout.schema_files import described_schema_layout
from tests.opus_import.conftest import make_context


def _column(name: str, column_type: str, **fields: Any) -> Column:
    """Build a column, not nullable, whose data type is its type's first word."""
    data_type = column_type.split('(')[0].split(' ')[0]
    return Column(name=name, column_type=column_type, data_type=data_type, nullable=False, **fields)


def _ascii(name: str, length: int) -> Column:
    """Build an ASCII ``varchar``, as the import makes one."""
    return _column(
        name, f'varchar({length})', charset='ascii', collation='ascii_general_ci', length=length
    )


def _utf8(name: str, column_type: str, length: int | None = None) -> Column:
    """Build a ``utf8mb4`` text column of the schema's default collation."""
    return _column(
        name, column_type, charset='utf8mb4', collation='utf8mb4_0900_ai_ci', length=length
    )


def _key(name: str, unique: bool, *columns: str) -> Key:
    """Build a key of whole columns."""
    return Key(name, unique, tuple(KeyPart(column) for column in columns))


_ID = _column('id', 'int unsigned', auto_increment=True)

_CART = Table(
    name='cart',
    columns=(
        _ascii('session_id', 40),
        _column('obs_general_id', 'int unsigned'),
        _ascii('opus_id', 50),
        _column('recycled', 'tinyint'),
        _ID,
    ),
    primary_key=('id',),
    keys=(
        _key('all_fields', True, 'session_id', 'obs_general_id'),
        _key('obs_general_id', False, 'obs_general_id'),
        _key('opus_id', False, 'opus_id'),
        _key('session_id', False, 'session_id'),
    ),
    foreign_keys=(
        ForeignKey(
            'cart_ibfk_1', ('obs_general_id',), 'obs_general_rows', ('id',), 'CASCADE', 'CASCADE'
        ),
    ),
    auto_increment=1,
    create_statement='',
)

_CONTEXTS = Table(
    name='contexts',
    columns=(
        _utf8('name', 'varchar(50)', 50),
        _utf8('description', 'varchar(100)', 100),
        _utf8('parent', 'varchar(25)', 25),
        _ID,
    ),
    primary_key=('id',),
    keys=(_key('name', True, 'name'),),
    foreign_keys=(),
    auto_increment=1,
    create_statement='',
)

_DEFINITIONS = Table(
    name='definitions',
    columns=(
        _utf8('term', 'varchar(255)', 255),
        _utf8('context', 'varchar(50)', 50),
        _utf8('definition', 'text'),
        _ID,
    ),
    primary_key=('id',),
    keys=(
        _key('context', False, 'context'),
        _key('term', False, 'term'),
        _key('term_context', True, 'term', 'context'),
    ),
    foreign_keys=(
        ForeignKey(
            'definitions_ibfk_1', ('context',), 'contexts', ('name',), 'CASCADE', 'RESTRICT'
        ),
    ),
    auto_increment=1,
    create_statement='',
)

_DEFINITION = SchemaDefinition(
    's', 'utf8mb4', 'utf8mb4_0900_ai_ci', '8.0', (_CART, _CONTEXTS, _DEFINITIONS), ()
)

_EMPTY_PROFILE = TextProfile.from_json(json.dumps({'schema': 's', 'tables': {}}))


def _facts(table: TableLayout) -> dict[str, Any]:
    """Return what a table's layout is, its indexes counted in any order: their order is
    the load's, and an index given twice is not the same layout."""
    return {
        'columns': table.columns,
        'primary_key': (table.primary_key_name, table.primary_key),
        'indexes': collections.Counter(table.indexes),
        'upper_twins': collections.Counter(table.upper_twins),
        'foreign_keys': collections.Counter(table.foreign_keys),
    }


def _from_schema_files() -> SchemaLayout:
    """Lay the same tables out from their packaged schemas."""
    return described_schema_layout(
        {
            table.name: import_util.read_schema_for_table(make_context(), table.name) or []
            for table in _DEFINITION.tables
        }
    )


def test_a_catalog_and_the_schema_files_give_one_layout() -> None:
    """Every column, key, twin and foreign key alike, named alike."""
    from_catalog = copy_layout(_DEFINITION, roles={}, profile=_EMPTY_PROFILE)
    from_files = _from_schema_files()
    for table in _DEFINITION.tables:
        assert _facts(from_catalog.table(table.name)) == _facts(from_files.table(table.name))


def test_mysqls_index_for_a_foreign_key_is_named_by_its_column() -> None:
    """The index MySQL adds and the one the schema adapter adds have one name."""
    cart = _from_schema_files().table('cart')
    assert 'cart__obs_general_id__idx' in {index.name for index in cart.indexes}
    assert index_labels(_DEFINITION)['cart__obs_general_id__idx'] == ('obs_general_id', False)
