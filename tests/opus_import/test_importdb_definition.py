"""The neutral table definition, read from every packaged table schema.

`opus_import.importdb.definition.table_definition` is the one reader of a table schema's
columns and constraints; a brand renders its ``CREATE TABLE`` from what it returns. What
is worth pinning:

* **Every packaged schema reads**, and each column and constraint carries exactly what
  its schema entry says: nothing a renderer reads is lost or changed on the way.
* **MySQL renders the definition exactly as it rendered the schema itself**, statement
  for statement, for every packaged schema: `_schema_render` below is that rendering,
  straight from the schema entries, and the two must agree.
* **What the reader cannot read strictly it refuses**: a constraint other than a named
  unique one, an enum whose values are not a plain quoted list, a referenced column on a
  column that is not a foreign key.
"""

from __future__ import annotations

import json
from importlib.resources import files
from typing import Any

import pytest

from opus_import.importdb.definition import (
    ColumnDefinition,
    UniqueConstraint,
    table_definition,
)
from opus_import.importdb.settings import ConnectionSettings
from opus_import.importdb.super import ImportDBSuper
from opus_import.table_keys import create_time_keys, declared_keys, is_key_filtered_table

MySQLdb = pytest.importorskip('MySQLdb')

from opus_import.importdb.mysql import (  # noqa: E402 - follows the skip
    MYSQL_CHARSET_SQL,
    MYSQL_FIELD_TYPE_SQL,
    MYSQL_WIDTH_FIELD_TYPE,
    STATS_SAMPLE_PAGES,
    ImportDBMySQL,
)


def _packaged_schemas() -> list[tuple[str, list[dict[str, Any]]]]:
    """Return every packaged table schema, under the table names it is created as.

    ``mult.json`` is the schema of every mult table and ``obs_surface_geometry_target.json``
    that of every surface geometry category, so each is also read under one such name,
    the target's placeholders filled in as the import fills them.
    """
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


_SCHEMAS = _packaged_schemas()


class _RecordingDB(ImportDBMySQL):
    """A MySQL brand that records the statements it would send."""

    def __init__(self) -> None:
        # Deliberately skips ImportDBMySQL.__init__, which connects to a server.
        ImportDBSuper.__init__(self, ConnectionSettings('host', 'db', 'schema', 'u', 'p'))
        self.executed: list[str] = []
        self._table_names = set()
        self.default_engine = 'INNODB'

    def _execute(
        self, cmd: str, param_list: Any = None, cur: Any = None, mutates: bool = False
    ) -> None:
        self.executed.append(cmd)

    def create_obs_general_view(self, *args: Any, **kwargs: Any) -> None:
        """Leave the view out: only the table's statement is compared."""


def _schema_render(
    db: ImportDBMySQL, table_name: str, schema: list[dict[str, Any]], exists: bool
) -> str:
    """Return the ``CREATE TABLE`` MySQL renders for a schema, read from its entries alone.

    Parameters:
        db: The brand, for its quoting and its key clauses.
        table_name: The table.
        schema: Its schema entries.
        exists: True for ``IF NOT EXISTS``.

    Returns:
        The statement.
    """
    q = db.quote_identifier
    cmd = ''
    for column in schema:
        if 'pi_referred_slug' in column:
            continue
        if 'field_name' not in column and 'constraint' not in column:
            continue
        if cmd != '':
            cmd += ',\n'
        if 'constraint' in column:
            cmd += '  ' + column['constraint'] + '\n'
            continue
        field_type = column['field_type']
        cmd += f'  {q(column["field_name"])} '
        width = MYSQL_WIDTH_FIELD_TYPE.fullmatch(field_type)
        if field_type in MYSQL_FIELD_TYPE_SQL:
            cmd += MYSQL_FIELD_TYPE_SQL[field_type]
        elif width is not None:
            cmd += f'varchar({width[1]})'
        else:
            assert field_type == 'enum'
            cmd += f'enum({column["field_enum_options"]})'
        if column.get('field_charset') is not None:
            cmd += ' ' + MYSQL_CHARSET_SQL[column['field_charset']]
        default = column.get('field_default', 'NULL')
        if default is None:
            default = 'NULL'
        if column.get('field_notnull', False):
            cmd += ' NOT NULL'
            if default == 'NULL':
                default = ''
        if default != '':
            if default != 'NULL' and not default.removeprefix('-').isdigit():
                default = "'" + default + "'"
            cmd += f' DEFAULT {default}'
        if column.get('field_autoincrement', False):
            cmd += ' AUTO_INCREMENT'
    if is_key_filtered_table(table_name):
        keys = create_time_keys(table_name, schema)
    else:
        keys = declared_keys(schema)
    key_cmd = ',\n'.join(f'  {db._create_key_clause(key)}' for key in keys)
    if key_cmd != '':
        cmd += ',\n' + key_cmd
    if_not_exists = 'IF NOT EXISTS ' if exists else ''
    return (
        f'CREATE TABLE {if_not_exists}{q(table_name)} (\n{cmd}\n)'
        f' ENGINE=INNODB STATS_SAMPLE_PAGES={STATS_SAMPLE_PAGES}\n'
    )


def test_there_are_schemas_to_read() -> None:
    """Guard against the sweep below passing because it found nothing."""
    names = {name for name, _ in _SCHEMAS}
    assert {'obs_general', 'cart', 'definitions', 'mult_obs_general_planet_id'} <= names


@pytest.mark.parametrize(('table_name', 'schema'), _SCHEMAS, ids=[name for name, _ in _SCHEMAS])
def test_a_definition_carries_every_entry_of_its_schema(
    table_name: str, schema: list[dict[str, Any]]
) -> None:
    """Each column and constraint, in order, holds what its entry says, and the keys are
    the schema's declared keys."""
    definition = table_definition(table_name, schema)
    entries = [
        entry
        for entry in schema
        if 'pi_referred_slug' not in entry and ('field_name' in entry or 'constraint' in entry)
    ]

    assert definition.name == table_name
    assert len(definition.entries) == len(entries)
    for read, entry in zip(definition.entries, entries, strict=True):
        if 'constraint' in entry:
            assert isinstance(read, UniqueConstraint)
            assert (
                f'CONSTRAINT {read.name} UNIQUE ({",".join(read.columns)})' == entry['constraint']
            )
            continue
        assert isinstance(read, ColumnDefinition)
        assert read.name == entry['field_name']
        assert read.field_type == entry['field_type']
        assert read.not_null == bool(entry.get('field_notnull', False))
        assert read.default == (
            None if entry.get('field_default') in (None, 'NULL') else entry['field_default']
        )
        assert read.auto_increment == bool(entry.get('field_autoincrement', False))
        assert read.charset == entry.get('field_charset')
        assert read.form_type == entry.get('pi_form_type')
        if entry['field_type'] == 'enum':
            assert (
                ','.join(f"'{value}'" for value in read.enum_values) == entry['field_enum_options']
            )
        else:
            assert read.enum_values == ()
    assert list(definition.keys) == declared_keys(schema)


@pytest.mark.parametrize(('table_name', 'schema'), _SCHEMAS, ids=[name for name, _ in _SCHEMAS])
@pytest.mark.parametrize('exists', [True, False], ids=['if-not-exists', 'plain'])
def test_mysql_renders_the_definition_as_it_renders_the_schema(
    table_name: str, schema: list[dict[str, Any]], exists: bool
) -> None:
    """The statement from the definition is the statement from the schema's own entries."""
    db = _RecordingDB()

    assert db.create_table(table_name, schema, ignore_if_exists=exists) is True

    assert db.executed == [_schema_render(db, table_name, schema, exists)]


def test_the_primary_key_and_a_column_are_found_by_name() -> None:
    """``obs_general``'s first declared key is its primary key, and its columns are named."""
    schema = dict(_SCHEMAS)['obs_general']
    definition = table_definition('obs_general', schema)

    assert definition.primary_key is not None
    assert definition.primary_key.kind == 'primary'
    assert definition.column('opus_id') is not None
    assert definition.column('no_such_column') is None
    assert len(definition.columns) == sum(
        1 for e in schema if 'field_name' in e and 'pi_referred_slug' not in e
    )


@pytest.mark.parametrize(
    'text',
    [
        'CONSTRAINT one UNIQUE (a, b)',
        'CONSTRAINT one PRIMARY KEY (a)',
        'UNIQUE (a)',
        'CONSTRAINT one UNIQUE (a) COMMENT x',
        7,
    ],
    ids=['spaced-columns', 'not-unique', 'unnamed', 'trailing-text', 'not-text'],
)
def test_a_constraint_other_than_a_named_unique_one_is_refused(text: object) -> None:
    """Only ``CONSTRAINT <name> UNIQUE (<column>,...)`` is read."""
    with pytest.raises(ValueError, match='constraint entry'):
        table_definition('t', [{'field_name': 'a', 'field_type': 'uint4'}, {'constraint': text}])


@pytest.mark.parametrize(
    'options',
    [None, '', "'a', 'b'", 'a,b', "'a''b'"],
    ids=['absent', 'empty', 'spaced', 'unquoted', 'doubled-quote'],
)
def test_an_enum_whose_values_are_not_a_plain_quoted_list_is_refused(options: object) -> None:
    """An enum's values are ``'a','b',...`` and nothing else."""
    column: dict[str, Any] = {'field_name': 'e', 'field_type': 'enum'}
    if options is not None:
        column['field_enum_options'] = options
    with pytest.raises(ValueError, match='enum'):
        table_definition('t', [column])


def test_a_referenced_column_belongs_to_a_foreign_key() -> None:
    """``field_key_foreign`` on a column that is not a foreign key is refused."""
    column = {'field_name': 'c', 'field_type': 'uint4', 'field_key_foreign': ['t', 'id']}
    with pytest.raises(ValueError, match='foreign key'):
        table_definition('t', [column])


def test_a_default_of_null_in_any_spelling_is_no_default() -> None:
    """Absent, null and ``'NULL'`` all read as None; an empty default is kept."""
    definition = table_definition(
        't',
        [
            {'field_name': 'a', 'field_type': 'uint4'},
            {'field_name': 'b', 'field_type': 'uint4', 'field_default': None},
            {'field_name': 'c', 'field_type': 'uint4', 'field_default': 'NULL'},
            {'field_name': 'd', 'field_type': 'varchar5', 'field_default': ''},
        ],
    )
    assert [column.default for column in definition.columns] == [None, None, None, '']
