"""Sessions and carts carried over from a served schema into the schema a deploy promotes.

Each case copies the main run's schema twice: one copy stands for the schema being
served, holding the sessions and cart rows planted in it, and the other for the new
schema, which lacks one observation the served schema has and holds stale rows of its
own. ``opus_import --carry-over-sessions-from`` runs with the new copy as its target.
What is worth pinning, and why:

* **A cart row moves to the target's observation id, by OPUS ID, and only while its
  session lives.** The served schema's ids are another import's; a row whose observation
  the target lacks, or whose session expired, is dropped and counted.
* **The step empties the target first,** so running it again gives the same result, and
  so a rollback, which is a promotion toward the previous schema, replaces that schema's
  rows rather than adding to them.
* **It depends on neither schema's ``cart`` character sets nor on columns one release's
  ``cart`` has and another's lacks,** since the two schemas belong to different releases.
* **Only the sessions that own a cart row are carried**, since a session holds nothing
  else a visitor would miss, and the served schema keeps one for every cookieless API
  caller.
* **A source it cannot read fails before anything is written, and a failure after the
  target was emptied leaves it as it was**, since the deletes and the inserts are one
  transaction. An unsafe schema name is logged with its reason.
* **Expiry is judged in UTC**, as Django stores it, whatever the connection's time zone.
"""

from __future__ import annotations

import contextlib
import datetime
from typing import TYPE_CHECKING

import pytest

from import_tests.tools import brand_sql, build_run, golden_io
from import_tests.tools.db_credentials import open_import_db
from opus_import.importdb.pg_layout.column_types import APPLICATION_TEXT_COLLATION, C_COLLATION

if TYPE_CHECKING:
    from import_tests.tools.golden_io import DatabaseCredentials

#: The session the served schema's carts belong to, and one that has expired.
_LIVE, _EXPIRED = 'carry-live', 'carry-expired'

#: A live session of the served schema that owns no cart row, which is not carried.
_CARTLESS = 'carry-cartless'

#: A session and a cart row the target holds before the carry-over, which it removes.
_STALE = 'carry-stale'

#: The character sets a release's ``cart`` identifiers may be declared in on MySQL, and
#: the collations they may compare in on PostgreSQL, which has no character set a column.
_CHARSETS = ('ascii', 'utf8mb4')
_COLLATIONS = (C_COLLATION.name, APPLICATION_TEXT_COLLATION.name)


def _run_sql(credentials: DatabaseCredentials, schema: str, *statements: str) -> None:
    """Run statements on one connection, with foreign key checks off, and commit.

    The planted cart rows name observation ids the source does not hold, as a schema an
    earlier import numbered would; with the checks off the server takes them.
    """
    with contextlib.closing(golden_io.connect(credentials, schema)) as connection:
        with contextlib.closing(connection.cursor()) as cursor:
            cursor.execute(brand_sql.foreign_key_checks(credentials, enabled=False))
            for statement in statements:
                cursor.execute(statement)
        connection.commit()


def _cart(credentials: DatabaseCredentials, schema: str) -> list[tuple[object, ...]]:
    """Return a schema's cart rows, without their own ids, in a stable order."""
    return golden_io.query(
        credentials,
        schema,
        'SELECT session_id, obs_general_id, opus_id, recycled FROM cart ORDER BY session_id, opus_id',
    )


def _sessions(credentials: DatabaseCredentials, schema: str) -> list[str]:
    """Return a schema's session keys, sorted."""
    rows = golden_io.query(credentials, schema, 'SELECT session_key FROM django_session')
    return sorted(str(row[0]) for row in rows)


def _identifier_charset(credentials: DatabaseCredentials, schema: str) -> str:
    """Return the character set a schema's ``cart.session_id`` is declared in."""
    rows = golden_io.query(
        credentials, None, brand_sql.text_identifier_class(credentials), [schema]
    )
    return str(rows[0][0])


def _other_identifiers(credentials: DatabaseCredentials, other: str) -> str:
    """Return the ``ALTER TABLE`` that gives the cart's identifiers the other character set
    or collation, and a column the target's cart lacks."""
    if brand_sql.is_postgresql(credentials):
        collation = brand_sql.quote(credentials, other)
        return (
            f'ALTER TABLE cart ALTER COLUMN session_id TYPE VARCHAR(80) COLLATE {collation}, '
            f'ALTER COLUMN opus_id TYPE VARCHAR(50) COLLATE {collation}, '
            'ADD COLUMN carried_at TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP'
        )
    return (
        f'ALTER TABLE cart MODIFY session_id VARCHAR(80) CHARACTER SET {other} NOT NULL, '
        f'MODIFY opus_id VARCHAR(50) CHARACTER SET {other} NOT NULL, '
        'ADD COLUMN carried_at TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP'
    )


def _pair(
    main_run: build_run.ImportRun,
    credentials: DatabaseCredentials,
    created_schemas: list[str],
    case: str,
) -> tuple[build_run.SchemaCopy, build_run.SchemaCopy, str, int]:
    """Make the served and the new schema, and plant their rows.

    Returns:
        The served copy, the new copy, the OPUS ID both hold, and its id in the new copy.
    """
    served = build_run.copy_run_schema(main_run, credentials, created_schemas, f'{case}_served')
    new = build_run.copy_run_schema(main_run, credentials, created_schemas, f'{case}_new')
    (kept, kept_id), (gone, _gone_id) = golden_io.query(
        credentials, new.schema, 'SELECT opus_id, id FROM obs_general ORDER BY id LIMIT 2'
    )
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    later = (now + datetime.timedelta(days=1)).isoformat(sep=' ', timespec='seconds')
    earlier = (now - datetime.timedelta(days=1)).isoformat(sep=' ', timespec='seconds')
    _run_sql(credentials, new.schema, f"DELETE FROM obs_general WHERE opus_id = '{gone}'")
    _run_sql(
        credentials,
        new.schema,
        f"INSERT INTO django_session (session_key, session_data, expire_date) VALUES ('{_STALE}', '', '{later}')",
        'INSERT INTO cart (session_id, obs_general_id, opus_id, recycled) '
        f"VALUES ('{_STALE}', {kept_id}, '{kept}', 0)",
    )
    _run_sql(
        credentials,
        served.schema,
        'INSERT INTO django_session (session_key, session_data, expire_date) VALUES '
        f"('{_LIVE}', 'data', '{later}'), ('{_EXPIRED}', 'data', '{earlier}'), "
        f"('{_CARTLESS}', 'data', '{later}')",
        'INSERT INTO cart (session_id, obs_general_id, opus_id, recycled) VALUES '
        f"('{_LIVE}', 900001, '{kept}', 1), ('{_LIVE}', 900002, '{gone}', 0), "
        f"('{_EXPIRED}', 900003, '{kept}', 0)",
    )
    return served, new, str(kept), int(kept_id)


@pytest.mark.parametrize('served_charset', ['same', 'other'])
def test_the_carry_over_moves_live_carts_to_the_targets_ids_and_repeats(
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
    served_charset: str,
) -> None:
    """One row carried under the target's id, two dropped and counted, twice over; the
    session without a cart is not carried.

    In the ``other`` case the served schema's cart identifiers are in the other
    character set from the target's, and its cart has a column the target's lacks.
    """
    served, new, kept, kept_id = _pair(
        main_run, db_credentials, created_schemas, f'carry_{served_charset}'
    )
    if served_charset == 'other':
        target_charset = _identifier_charset(db_credentials, new.schema)
        classes = _COLLATIONS if brand_sql.is_postgresql(db_credentials) else _CHARSETS
        other = next(charset for charset in classes if charset != target_charset)
        _run_sql(db_credentials, served.schema, _other_identifiers(db_credentials, other))
        assert _identifier_charset(db_credentials, served.schema) == other
    planted = _cart(db_credentials, served.schema)
    for _ in range(2):
        result = new.step('--carry-over-sessions-from', served.schema)
        assert result.returncode == 0, result.stderr[-2000:]
        assert (
            'Carried over 1 sessions and 1 cart rows; dropped 2 of the 3 cart rows' in result.stdout
        )
        assert _sessions(db_credentials, new.schema) == [_LIVE]
        assert _cart(db_credentials, new.schema) == [(_LIVE, kept_id, kept, 1)]
    assert new.errors() == ''
    assert _cart(db_credentials, served.schema) == planted
    assert _sessions(db_credentials, served.schema) == sorted([_CARTLESS, _EXPIRED, _LIVE])


def test_a_source_without_the_tables_fails_before_writing(
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
) -> None:
    """The target keeps its rows, and the step exits non-zero naming the failure."""
    served, new, kept, kept_id = _pair(main_run, db_credentials, created_schemas, 'carry_missing')
    _run_sql(db_credentials, served.schema, 'DROP TABLE cart')
    result = new.step('--carry-over-sessions-from', served.schema)
    assert result.returncode != 0
    assert 'Failed to carry sessions and carts over' in new.errors()
    assert _sessions(db_credentials, new.schema) == [_STALE]
    assert _cart(db_credentials, new.schema) == [(_STALE, kept_id, kept, 0)]


def test_a_failure_after_the_deletes_leaves_the_target_as_it_was(
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
) -> None:
    """The deletes and the inserts are one transaction, rolled back together.

    The served schema's ``cart`` lacks ``recycled``, so the reads pass and the cart's
    ``INSERT`` fails after both tables were emptied and the sessions copied.
    """
    served, new, kept, kept_id = _pair(main_run, db_credentials, created_schemas, 'carry_rollback')
    _run_sql(db_credentials, served.schema, 'ALTER TABLE cart DROP COLUMN recycled')
    result = new.step('--carry-over-sessions-from', served.schema)
    assert result.returncode != 0
    assert 'Failed to carry sessions and carts over' in new.errors()
    assert _sessions(db_credentials, new.schema) == [_STALE]
    assert _cart(db_credentials, new.schema) == [(_STALE, kept_id, kept, 0)]


def test_an_unsafe_schema_name_is_logged_with_its_reason(
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
) -> None:
    """A name the server would have to quote is refused, in the error log, writing nothing."""
    _served, new, kept, kept_id = _pair(main_run, db_credentials, created_schemas, 'carry_unsafe')
    result = new.step('--carry-over-sessions-from', 'opus-served')
    assert result.returncode != 0
    assert "Failed to carry sessions and carts over from 'opus-served'" in new.errors()
    assert 'Unsafe SQL identifier' in new.errors()
    assert _cart(db_credentials, new.schema) == [(_STALE, kept_id, kept, 0)]


@pytest.mark.parametrize('time_zone', ['+09:00', '-09:00'])
def test_expiry_is_judged_in_utc_whatever_the_sessions_time_zone(
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
    time_zone: str,
) -> None:
    """Django stores ``expire_date`` in UTC; minutes either side of now tell UTC from local.

    The carry-over runs in this process on a connection whose time zone is nine hours
    from UTC, where ``NOW()`` would call both sessions below live or both expired.
    """
    served, new, kept, _kept_id = _pair(
        main_run, db_credentials, created_schemas, f'carry_tz{time_zone[0] == "+"}'
    )
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    soon = (now + datetime.timedelta(minutes=5)).isoformat(sep=' ', timespec='seconds')
    gone = (now - datetime.timedelta(minutes=5)).isoformat(sep=' ', timespec='seconds')
    _run_sql(
        db_credentials,
        served.schema,
        'INSERT INTO django_session (session_key, session_data, expire_date) VALUES '
        f"('carry-soon', 'data', '{soon}'), ('carry-just-gone', 'data', '{gone}')",
        'INSERT INTO cart (session_id, obs_general_id, opus_id, recycled) VALUES '
        f"('carry-soon', 900011, '{kept}', 0), ('carry-just-gone', 900012, '{kept}', 0)",
    )
    db = open_import_db(db_credentials, new.schema, bulk_load=False)
    try:
        with db.conn.cursor() as cursor:
            cursor.execute(brand_sql.set_time_zone(db_credentials, time_zone))
        brand_sql.end_implicit_transaction(db_credentials, db.conn)
        db.carry_over_sessions(served.schema)
    finally:
        db.close()
    assert _sessions(db_credentials, new.schema) == sorted(['carry-soon', _LIVE])
