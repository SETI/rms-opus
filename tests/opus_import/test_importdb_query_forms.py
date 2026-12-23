"""Each brand's form of the parts of a step's own query that differ by brand.

MySQL's forms are the text the steps sent before they asked the database object for them,
so its statements do not change; PostgreSQL's give the same results on the application
layout, as the import suite's live layer test of them shows. Each form is pinned here
for both brands, with the parameters a caller binds, and `count_nulls` with the one
query it sends and the counts it returns.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.mysql import ImportDBMySQL
from opus_import.importdb.mysql_queries import MySQLQueries, integer_field_type_limit
from opus_import.importdb.postgresql.connection import MAX_BOUND_PARAMETERS
from opus_import.importdb.settings import ConnectionSettings
from opus_import.importdb.super import ImportDBSuper, ResultRow

from ._pg_standin import Connection, open_brand, query_events

psycopg = pytest.importorskip('psycopg')

#: A qualified, quoted column, as a step passes one in each brand's quoting.
_MYSQL_COLUMN = '`c`.`x`'
_PG_COLUMN = '"c"."x"'

#: Each form: its method, then MySQL's text and PostgreSQL's for `_MYSQL_COLUMN` and
#: `_PG_COLUMN`.
_FORMS = [
    ('null_safe_equal', '`c`.`x` <=> %s', '"c"."x" IS NOT DISTINCT FROM %s'),
    ('like_ignoring_case', '`c`.`x` LIKE %s', 'upper("c"."x") COLLATE "C" LIKE upper(%s)'),
    ('folded_text', '`c`.`x`', 'upper("c"."x") COLLATE "C"'),
    ('_null_count', 'SUM(`c`.`x` IS NULL)', 'COUNT(*) - COUNT("c"."x")'),
]


#: A number's text on PostgreSQL for each ``field_type``: a ``real4`` through ``numeric``,
#: a ``real8``'s shortest text through ``numeric``, anything else cast as it is.
_NUMBER_TEXTS = [
    ('real4', 'CAST(CAST("c"."x" AS numeric) AS text)'),
    ('real8', 'CAST(CAST(CAST("c"."x" AS text) AS numeric) AS text)'),
    ('uint4', 'CAST("c"."x" AS text)'),
]


class _SelectingMySQL(ImportDBMySQL):
    """The MySQL brand with no connection, answering every query with one row."""

    def __init__(self, row: ResultRow) -> None:
        # Deliberately skips ImportDBMySQL.__init__, which connects to a server.
        ImportDBSuper.__init__(
            self, ConnectionSettings('host', 'db', 'schema', 'user', 'password'), logger=None
        )
        self.row = row
        self.selects: list[tuple[str, Sequence[Any] | None]] = []

    def general_select(
        self, cmd: str, param_list: Sequence[Any] | None = None
    ) -> Sequence[ResultRow]:
        """Record the query and give the one row."""
        self.selects.append((cmd, param_list))
        return [self.row]


@pytest.mark.parametrize(
    ('method', 'mysql_text', 'postgresql_text'), _FORMS, ids=[form[0] for form in _FORMS]
)
def test_each_form_is_mysqls_text_and_postgresqls_own(
    monkeypatch: pytest.MonkeyPatch, method: str, mysql_text: str, postgresql_text: str
) -> None:
    """MySQL's form is the text the step wrote; PostgreSQL's is its counterpart."""
    db, _conn = open_brand(monkeypatch)
    assert getattr(MySQLQueries, method)(_MYSQL_COLUMN) == mysql_text
    assert getattr(db, method)(_PG_COLUMN) == postgresql_text


@pytest.mark.parametrize(('field_type', 'text'), _NUMBER_TEXTS, ids=[t[0] for t in _NUMBER_TEXTS])
def test_a_number_is_text_as_mysql_writes_it_or_null(
    monkeypatch: pytest.MonkeyPatch, field_type: str, text: str
) -> None:
    """MySQL's ``IFNULL`` whatever the type; PostgreSQL's cast, by the type, under ``"C"``."""
    db, _conn = open_brand(monkeypatch)
    assert MySQLQueries.value_or_null_text(_MYSQL_COLUMN, field_type) == "IFNULL(`c`.`x`, 'NULL')"
    assert (
        db.value_or_null_text(_PG_COLUMN, field_type) == f'COALESCE({text}, \'NULL\') COLLATE "C"'
    )


def test_repeated_values_group_by_the_column_or_its_upper_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MySQL groups by the column under its collation; PostgreSQL by its upper case,
    naming each group by its least text."""
    db, _conn = open_brand(monkeypatch)
    assert MySQLQueries.repeated_values_query(
        '`opus_id`', '`obs_general` `i`', '`i`.`a` <= %s'
    ) == (
        'SELECT `opus_id` FROM `obs_general` `i` WHERE `i`.`a` <= %s '
        'GROUP BY `opus_id` HAVING COUNT(*) > 1'
    )
    assert db.repeated_values_query('"opus_id"', '"obs_general" "i"', '"i"."a" <= %s') == (
        'SELECT MIN("opus_id") AS "opus_id" FROM "obs_general" "i" WHERE "i"."a" <= %s '
        'GROUP BY upper("opus_id") COLLATE "C" HAVING COUNT(*) > 1'
    )


def test_a_list_of_values_is_a_placeholder_each_or_one_array(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MySQL's ``IN`` has a placeholder per value; PostgreSQL binds the list as one array,
    however long it is."""
    mysql = _SelectingMySQL(())
    assert mysql.in_values_condition('`id`', (3, 4, 5)) == ('`id` IN (%s,%s,%s)', [3, 4, 5])
    db, _conn = open_brand(monkeypatch)
    ids = range(MAX_BOUND_PARAMETERS + 1)
    assert db.in_values_condition('"id"', ids) == ('"id" = ANY(%s)', [list(ids)])


@pytest.mark.parametrize(
    ('row', 'counts'), [((None, None), [0, 0]), ((2, 0), [2, 0])], ids=['no-row', 'rows']
)
def test_mysql_counts_nulls_in_one_query_of_sums(row: ResultRow, counts: list[int]) -> None:
    """One query of ``SUM(... IS NULL)``, whose NULL for no row is 0."""
    db = _SelectingMySQL(row)
    assert db.count_nulls(['`a`', '`b`'], '`t` WHERE `g` = %s', [3]) == counts
    assert db.selects == [('SUM(`a` IS NULL), SUM(`b` IS NULL) FROM `t` WHERE `g` = %s', [3])]


def test_postgresql_counts_nulls_in_one_query_of_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """One query of ``COUNT(*) - COUNT(...)``, each count an integer."""
    db, conn = open_brand(monkeypatch, Connection({'SELECT COUNT(*) - ': [(2, 0)]}))
    assert db.count_nulls(['"a"', '"b"'], '"t"') == [2, 0]
    assert conn.events == query_events(
        'SELECT COUNT(*) - COUNT("a"), COUNT(*) - COUNT("b") FROM "t"'
    )


@pytest.mark.parametrize(
    ('table', 'column', 'mysql', 'postgresql'),
    [('mult', 'id', 65_535, 32_767), ('obs_general', 'id', 4_294_967_295, 2_147_483_647)],
)
def test_the_largest_id_is_the_column_types_on_each_brand(
    monkeypatch: pytest.MonkeyPatch, table: str, column: str, mysql: int, postgresql: int
) -> None:
    """MySQL's types are unsigned; the PostgreSQL layout's are signed, of the same width."""
    db, _conn = open_brand(monkeypatch)
    assert MySQLQueries.largest_integer(table, column) == mysql
    assert db.largest_integer(table, column) == postgresql


@pytest.mark.parametrize(
    ('table', 'column'),
    [('no_such_table', 'id'), ('mult', 'no_such_column'), ('mult', 'value')],
    ids=['no-schema', 'no-column', 'text-column'],
)
def test_a_largest_value_of_no_integer_column_is_refused(
    monkeypatch: pytest.MonkeyPatch, table: str, column: str
) -> None:
    """A table with no packaged schema, or a column that is not an integer, has none."""
    db, _conn = open_brand(monkeypatch)
    message = f'No packaged schema gives "{table}" an integer column "{column}"'
    with pytest.raises(ImportDBError, match=message):
        MySQLQueries.largest_integer(table, column)
    with pytest.raises(ImportDBError, match=message):
        db.largest_integer(table, column)


@pytest.mark.parametrize(
    ('field_type', 'largest'),
    [
        ('uint1', 255),
        ('uint3', 16_777_215),
        ('uint8', 2**64 - 1),
        ('int1', 127),
        ('int4', 2**31 - 1),
        ('mult_idx', 65_535),
        ('flag_yesno', 65_535),
        ('real4', None),
        ('varchar50', None),
    ],
)
def test_mysqls_largest_value_is_the_field_types_width(
    field_type: str, largest: int | None
) -> None:
    """An integer type's width, signed unless its name starts with ``u``; None for others."""
    assert integer_field_type_limit(field_type) == largest
