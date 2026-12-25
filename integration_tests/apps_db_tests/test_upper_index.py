"""Tests of the SQL dialect's question of an ``upper()`` index, against the server's catalog.

`opus_app.apps.tools.sql_dialect.SQLDialect.column_leads_upper_index` decides whether the
autocomplete's PostgreSQL statement may step through an index; these ask it of the
database the import test sequence built, on whichever brand the configuration names.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from opus_app.apps.tools import sql_dialect
from opus_app.apps.tools.sql_dialect import postgresql as postgresql_dialect

from ..brand import ON_MYSQL


@pytest.fixture(autouse=True)
def fresh_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ask the catalog afresh in each test, not the answers other tests kept."""
    monkeypatch.setattr(postgresql_dialect, '_UPPER_INDEX_ANSWERS', {})


@pytest.mark.parametrize(
    ('table', 'column', 'nulls_first', 'on_postgresql'),
    [
        ('obs_pds', 'bundle_id', False, True),
        ('obs_pds', 'bundle_id', True, False),
        ('obs_pds', 'note', True, True),
        ('obs_pds', 'note', False, False),
        ('obs_mission_cassini', 'activity_name', True, True),
        ('obs_mission_cassini', 'sequence_id', True, False),
        ('obs_surface_geometry', 'target_list', True, False),
        ('obs_general', 'opus_id', False, False),
        ('obs_pds', 'no_such_column', False, False),
        ('no_such_table', 'bundle_id', False, False),
    ],
)
def test_the_catalog_says_which_columns_lead_an_upper_index(
    table: str, column: str, nulls_first: bool, on_postgresql: bool
) -> None:
    """A column with its upper() twin, in the order asked for, is true on PostgreSQL; a
    column without one, the other order, a view, and a missing column or table are false.
    MySQL sends nothing and says false."""
    dialect = sql_dialect.current()
    with CaptureQueriesContext(connection) as queries:
        answer = dialect.column_leads_upper_index(
            connection, table, column, nulls_first=nulls_first
        )
        again = dialect.column_leads_upper_index(connection, table, column, nulls_first=nulls_first)
    assert answer is again is (on_postgresql and not ON_MYSQL)
    assert len(queries.captured_queries) == (0 if ON_MYSQL else 1)


@pytest.fixture
def indexed_temporary_table() -> Iterator[None]:
    """A temporary table with upper() indexes of a varchar and a text column, on PostgreSQL.

    The search path resolves a temporary table's name first, and the table ends with
    the session if the test does not drop it.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            'CREATE TEMPORARY TABLE upper_index_probe (v varchar(20) COLLATE "C",'
            ' t text COLLATE "C" NOT NULL, u text COLLATE "C")'
        )
        cursor.execute('CREATE INDEX ON upper_index_probe (upper(v) NULLS FIRST)')
        cursor.execute('CREATE INDEX ON upper_index_probe (upper(t))')
        cursor.execute('CREATE INDEX ON upper_index_probe (upper(u)) WHERE u IS NOT NULL')
    yield
    with connection.cursor() as cursor:
        cursor.execute('DROP TABLE upper_index_probe')


@pytest.mark.skipif(ON_MYSQL, reason='MySQL asks no catalog')
@pytest.mark.usefixtures('indexed_temporary_table')
@pytest.mark.parametrize(
    ('column', 'nulls_first', 'expected'),
    [('v', True, True), ('v', False, False), ('t', False, True), ('u', True, False)],
)
def test_the_catalog_reads_each_form_the_server_prints(
    column: str, nulls_first: bool, expected: bool
) -> None:
    """``upper(<varchar>::text)`` and ``upper(<text>)`` both count; a partial index does not."""
    assert (
        sql_dialect.current().column_leads_upper_index(
            connection, 'upper_index_probe', column, nulls_first=nulls_first
        )
        is expected
    )
