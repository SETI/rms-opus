"""The suite's own statements, in the form of the brand its credentials name.

The import reaches its server through `opus_import.importdb`; the suite reads and
arranges schemas beside it with a little raw SQL of its own. A statement whose form
differs by brand has a function here that names what it asks; a form one test alone
writes may instead be chosen in that test by `by_brand`, or read from a table of the
test's own keyed by the credentials' brand.

On MySQL a run's schema is a database, reached by naming it on connect; on PostgreSQL
it is a schema of the credentials' database, reached by putting it alone on the
``search_path``. A PostgreSQL connection reads and sends values as MySQL's driver does
(`opus_import.importdb.postgresql.connection.register_mysql_forms`), which is what the
import's own connection does, so a golden reads the same text from either brand.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import MySQLdb

from opus_import.importdb.definition import ColumnDefinition, packaged_table_definition
from opus_import.importdb.pg_layout.names import enum_type_name
from opus_import.importdb.postgresql.connection import APPLICATION_NAME, register_mysql_forms
from opus_import.importdb.postgresql.locks import HOLDER_QUERY, advisory_lock_key
from opus_support.postgresql import libpq_options

if TYPE_CHECKING:
    from import_tests.tools.golden_io import DatabaseCredentials

#: The only identifier shape OPUS uses, which makes quoting by wrapping safe.
_IDENTIFIER = re.compile(r'\A[A-Za-z0-9_]+\Z')


def is_postgresql(credentials: DatabaseCredentials) -> bool:
    """Return whether the credentials name a PostgreSQL server.

    Parameters:
        credentials: How to reach the server.

    Returns:
        True for PostgreSQL, False for MySQL.
    """
    return credentials.brand.upper() == 'POSTGRESQL'


def by_brand[T](credentials: DatabaseCredentials, *, mysql: T, postgresql: T) -> T:
    """Return the form of something a test writes that suits the credentials' brand.

    For a statement or a part of one written for one test alone; a form more than one
    module writes has a function of its own here.

    Parameters:
        credentials: How to reach the server.
        mysql: MySQL's form.
        postgresql: PostgreSQL's form.

    Returns:
        The brand's form.
    """
    return postgresql if is_postgresql(credentials) else mysql


def quote(credentials: DatabaseCredentials, name: str) -> str:
    """Return an identifier quoted as the brand quotes one.

    Parameters:
        credentials: How to reach the server.
        name: A table, column, schema or alias name, of OPUS's shape.

    Returns:
        The name in backticks on MySQL, in double quotes on PostgreSQL.

    Raises:
        ValueError: If the name is not of OPUS's shape.
    """
    if _IDENTIFIER.match(name) is None:
        raise ValueError(f'{name!r} is not an OPUS identifier')
    return f'"{name}"' if is_postgresql(credentials) else f'`{name}`'


def connect(credentials: DatabaseCredentials, schema: str | None) -> Any:
    """Open a connection to the server, optionally in a schema.

    Parameters:
        credentials: How to reach the server.
        schema: The schema to work in, or None for none -- which is what creating or
            dropping one needs.

    Returns:
        The open connection, outside autocommit. The caller commits and closes it.
    """
    if is_postgresql(credentials):
        # Imported here: the PostgreSQL driver is installed only with its extra.
        import psycopg

        settings = {'TimeZone': 'UTC'}
        if schema is not None:
            settings['search_path'] = quote(credentials, schema)
        connection = psycopg.connect(
            host=credentials.host,
            dbname=credentials.database,
            user=credentials.user,
            password=credentials.password,
            options=libpq_options(settings),
        )
        register_mysql_forms(connection)
        return connection
    if schema is None:
        return MySQLdb.connect(
            host=credentials.host, user=credentials.user, passwd=credentials.password
        )
    return MySQLdb.connect(
        host=credentials.host, user=credentials.user, passwd=credentials.password, db=schema
    )


def create_schema(credentials: DatabaseCredentials, schema: str) -> str:
    """Return the statement that creates an empty schema.

    Parameters:
        credentials: How to reach the server.
        schema: The schema.

    Returns:
        ``CREATE DATABASE`` on MySQL, ``CREATE SCHEMA`` on PostgreSQL.
    """
    kind = 'SCHEMA' if is_postgresql(credentials) else 'DATABASE'
    return f'CREATE {kind} {quote(credentials, schema)}'


def drop_schema(credentials: DatabaseCredentials, schema: str) -> str:
    """Return the statement that drops a schema, if it exists, with all it holds.

    Parameters:
        credentials: How to reach the server.
        schema: The schema.

    Returns:
        ``DROP DATABASE IF EXISTS`` on MySQL, ``DROP SCHEMA IF EXISTS ... CASCADE`` on
        PostgreSQL.
    """
    if is_postgresql(credentials):
        return f'DROP SCHEMA IF EXISTS {quote(credentials, schema)} CASCADE'
    return f'DROP DATABASE IF EXISTS {quote(credentials, schema)}'


def primary_key_query(credentials: DatabaseCredentials) -> str:
    """Return the query for a table's primary key columns, in key order.

    Parameters:
        credentials: How to reach the server.

    Returns:
        The query; it takes the schema and the table, and gives one column name a row.
    """
    if is_postgresql(credentials):
        return (
            'SELECT k.column_name FROM information_schema.table_constraints c '
            'JOIN information_schema.key_column_usage k '
            'ON k.constraint_schema = c.constraint_schema '
            'AND k.constraint_name = c.constraint_name AND k.table_name = c.table_name '
            "WHERE c.table_schema = %s AND c.table_name = %s AND c.constraint_type = 'PRIMARY KEY' "
            'ORDER BY k.ordinal_position'
        )
    return (
        'SELECT COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE '
        'WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND CONSTRAINT_NAME = %s '
        'ORDER BY ORDINAL_POSITION'
    )


def primary_key_parameters(credentials: DatabaseCredentials, schema: str, table: str) -> list[str]:
    """Return the parameters of `primary_key_query`.

    Parameters:
        credentials: How to reach the server.
        schema: The schema.
        table: The table, as the schema holds it.

    Returns:
        The schema and the table, and on MySQL the key's name, ``PRIMARY``.
    """
    if is_postgresql(credentials):
        return [schema, table]
    return [schema, table, 'PRIMARY']


def null_safe_equal(credentials: DatabaseCredentials, left: str, right: str) -> str:
    """Return the test that two expressions are equal, NULL equal to NULL.

    Parameters:
        credentials: How to reach the server.
        left: One expression.
        right: The other.

    Returns:
        ``<=>`` on MySQL, ``IS NOT DISTINCT FROM`` on PostgreSQL.
    """
    operator = 'IS NOT DISTINCT FROM' if is_postgresql(credentials) else '<=>'
    return f'{left} {operator} {right}'


#: An identifier the suite's own statements quote as MySQL does.
_BACKTICKED = re.compile(r'`([A-Za-z0-9_]+)`')


def requoted(credentials: DatabaseCredentials, statement: str) -> str:
    """Return one of the suite's own statements with its identifiers quoted for the brand.

    The suite writes its statements with MySQL's backticks. On MySQL the statement is
    returned as it is; on PostgreSQL each backticked OPUS identifier is double-quoted
    instead. Nothing else of the statement changes: a form that differs otherwise is a
    function of this module.

    Parameters:
        credentials: How to reach the server.
        statement: The statement.

    Returns:
        The statement in the brand's quoting.
    """
    if not is_postgresql(credentials):
        return statement
    return _BACKTICKED.sub(r'"\1"', statement)


def json_integers(credentials: DatabaseCredentials, column: str) -> str:
    """Return a ``FROM`` item of the integers a JSON list column holds, one a row.

    Parameters:
        credentials: How to reach the server.
        column: The column, qualified and backticked.

    Returns:
        The item, aliased ``j``, its one column ``v``: ``JSON_TABLE`` on MySQL,
        ``jsonb_array_elements_text`` on PostgreSQL.
    """
    if is_postgresql(credentials):
        return (
            f'LATERAL (SELECT CAST(`e` AS integer) AS `v` '
            f'FROM jsonb_array_elements_text({column}) AS `e`) AS `j`'
        )
    return f"JSON_TABLE({column}, '$[*]' COLUMNS (`v` INT PATH '$')) AS `j`"


def json_list(credentials: DatabaseCredentials, *values: str) -> str:
    """Return the expression of a JSON list of the given expressions.

    Parameters:
        credentials: How to reach the server.
        *values: The list's members, as expressions or placeholders.

    Returns:
        ``JSON_ARRAY(...)`` on MySQL, ``jsonb_build_array(...)`` on PostgreSQL.
    """
    function = 'jsonb_build_array' if is_postgresql(credentials) else 'JSON_ARRAY'
    return f'{function}({", ".join(values)})'


def update_lowest_id(
    credentials: DatabaseCredentials, table: str, assignment: str, condition: str
) -> str:
    """Return the ``UPDATE`` of the row of least ``id`` among those a condition selects.

    Parameters:
        credentials: How to reach the server.
        table: The table, unquoted.
        assignment: The ``SET`` clause's text.
        condition: The ``WHERE`` clause's text.

    Returns:
        ``ORDER BY ... LIMIT 1`` on MySQL; on PostgreSQL, which has neither in an
        ``UPDATE``, the row whose ``id`` is the least the condition selects.
    """
    if is_postgresql(credentials):
        return (
            f'UPDATE `{table}` SET {assignment} WHERE `id` = '
            f'(SELECT MIN(`id`) FROM `{table}` WHERE {condition})'
        )
    return f'UPDATE `{table}` SET {assignment} WHERE {condition} ORDER BY `id` LIMIT 1'


def foreign_key_checks(credentials: DatabaseCredentials, *, enabled: bool) -> str:
    """Return the statement that turns a session's foreign key checks off or on.

    Parameters:
        credentials: How to reach the server.
        enabled: True to turn them on.

    Returns:
        ``SET SESSION foreign_key_checks`` on MySQL. On PostgreSQL, ``SET
        session_replication_role``, ``replica`` to turn them off, which only a
        superuser may set; a test that plants rows the keys would refuse needs one.
    """
    if is_postgresql(credentials):
        role = 'origin' if enabled else 'replica'
        return f'SET session_replication_role = {role}'
    return f'SET SESSION foreign_key_checks = {1 if enabled else 0}'


def drop_temporary_table(credentials: DatabaseCredentials, table: str) -> str:
    """Return the statement that drops a temporary table.

    Parameters:
        credentials: How to reach the server.
        table: The table, unquoted.

    Returns:
        ``DROP TEMPORARY TABLE`` on MySQL, ``DROP TABLE`` on PostgreSQL.
    """
    kind = 'TABLE' if is_postgresql(credentials) else 'TEMPORARY TABLE'
    return f'DROP {kind} {quote(credentials, table)}'


def set_time_zone(credentials: DatabaseCredentials, offset: str) -> str:
    """Return the statement that sets a session's time zone to an offset from UTC.

    Parameters:
        credentials: How to reach the server.
        offset: The offset, such as ``+09:00``, east of UTC positive.

    Returns:
        ``SET SESSION time_zone`` on MySQL; on PostgreSQL ``SET TIME ZONE INTERVAL``,
        which reads the offset's sign as MySQL does, where a bare offset would read it
        the POSIX way, west positive.
    """
    if is_postgresql(credentials):
        return f"SET TIME ZONE INTERVAL '{offset}' HOUR TO MINUTE"
    return f"SET SESSION time_zone = '{offset}'"


def end_implicit_transaction(credentials: DatabaseCredentials, connection: Any) -> None:
    """Commit what a statement sent outside a transaction began, where the brand began one.

    A PostgreSQL connection outside autocommit opens a transaction with its first
    statement, even a ``SET``, which the import's own transactions must not find open; a
    MySQL session setting opens none.

    Parameters:
        credentials: How to reach the server.
        connection: The driver's connection.
    """
    if is_postgresql(credentials):
        connection.commit()


def text_identifier_class(credentials: DatabaseCredentials) -> str:
    """Return the query for how a schema's ``cart.session_id`` compares its text.

    Parameters:
        credentials: How to reach the server.

    Returns:
        The query, taking the schema: the column's character set on MySQL, its collation
        on PostgreSQL.
    """
    column = 'COLLATION_NAME' if is_postgresql(credentials) else 'CHARACTER_SET_NAME'
    return (
        f'SELECT {column} FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s '
        "AND TABLE_NAME = 'cart' AND COLUMN_NAME = 'session_id'"
    )


def take_named_lock(credentials: DatabaseCredentials, cursor: Any, name: str) -> bool:
    """Take a named lock on a cursor's connection without waiting for it.

    Parameters:
        credentials: How to reach the server.
        cursor: A cursor of the connection to hold the lock.
        name: The lock's name (`opus_import.importdb.lock_name`).

    Returns:
        Whether the lock was taken: ``GET_LOCK`` on MySQL, the advisory lock of the
        name's key (`opus_import.importdb.postgresql.locks.advisory_lock_key`) on
        PostgreSQL.
    """
    if is_postgresql(credentials):
        cursor.execute('SELECT pg_try_advisory_lock(%s::bigint)', [advisory_lock_key(name)])
        return bool(cursor.fetchall()[0][0])
    cursor.execute('SELECT GET_LOCK(%s, 0)', [name])
    return bool(cursor.fetchall()[0][0])


def free_named_lock(credentials: DatabaseCredentials, cursor: Any, name: str) -> None:
    """Free a named lock `take_named_lock` took on a cursor's connection.

    Parameters:
        credentials: How to reach the server.
        cursor: A cursor of the connection that holds the lock.
        name: The lock's name.
    """
    if is_postgresql(credentials):
        cursor.execute('SELECT pg_advisory_unlock(%s::bigint)', [advisory_lock_key(name)])
        return
    cursor.execute('SELECT RELEASE_LOCK(%s)', [name])


def named_lock_holder_query(credentials: DatabaseCredentials, name: str) -> tuple[str, list[Any]]:
    """Return the query for the connection holding a named lock, and its parameters.

    Parameters:
        credentials: How to reach the server.
        name: The lock's name.

    Returns:
        ``IS_USED_LOCK`` on MySQL, which gives NULL for a free lock; on PostgreSQL the
        holder's backend process id from ``pg_locks``
        (`opus_import.importdb.postgresql.locks.HOLDER_QUERY`), no row for a free lock.
    """
    if is_postgresql(credentials):
        return HOLDER_QUERY, [advisory_lock_key(name)]
    return 'SELECT IS_USED_LOCK(%s)', [name]


def waiting_for_a_named_lock_query(credentials: DatabaseCredentials) -> str:
    """Return the query for how many other sessions wait for a named lock.

    Parameters:
        credentials: How to reach the server.

    Returns:
        The query, which counts on MySQL the sessions whose statement is a ``GET_LOCK``
        and on PostgreSQL the advisory locks of this database not yet granted, leaving
        the asking session out.
    """
    if is_postgresql(credentials):
        return (
            "SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
            'AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) '
            'AND pid <> pg_backend_pid()'
        )
    return (
        'SELECT COUNT(*) FROM information_schema.PROCESSLIST '
        "WHERE INFO LIKE 'SELECT GET_LOCK(%%' AND ID <> CONNECTION_ID()"
    )


def kill_connection(credentials: DatabaseCredentials, connection_id: int) -> tuple[str, list[Any]]:
    """Return the statement that ends another session, and its parameters.

    Parameters:
        credentials: How to reach the server.
        connection_id: The session's id: MySQL's connection id, PostgreSQL's backend
            process id.

    Returns:
        ``KILL`` on MySQL; ``pg_terminate_backend`` on PostgreSQL.
    """
    if is_postgresql(credentials):
        return 'SELECT pg_terminate_backend(%s)', [int(connection_id)]
    return f'KILL {int(connection_id)}', []


def current_schema(credentials: DatabaseCredentials) -> str:
    """Return the expression of the schema a connection works in.

    Parameters:
        credentials: How to reach the server.

    Returns:
        ``DATABASE()`` on MySQL, ``current_schema()`` on PostgreSQL.
    """
    return 'current_schema()' if is_postgresql(credentials) else 'DATABASE()'


def table_named_query(credentials: DatabaseCredentials, table: str) -> str:
    """Return the query that lists a table of the connection's schema by name, if it has it.

    Parameters:
        credentials: How to reach the server.
        table: The table's name.

    Returns:
        ``SHOW TABLES LIKE`` on MySQL; on PostgreSQL the same question of
        ``information_schema``. Either gives one row when the table exists, none when
        it does not.
    """
    if _IDENTIFIER.match(table) is None:
        raise ValueError(f'{table!r} is not an OPUS identifier')
    if is_postgresql(credentials):
        return (
            'SELECT table_name FROM information_schema.tables '
            f"WHERE table_schema = current_schema() AND table_name = '{table}'"
        )
    return f"SHOW TABLES LIKE '{table}'"


def read_committed(credentials: DatabaseCredentials) -> str:
    """Return the statement that has a session's transactions read committed rows.

    Parameters:
        credentials: How to reach the server.

    Returns:
        The ``SET`` for the session, as each brand spells it.
    """
    if is_postgresql(credentials):
        return 'SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL READ COMMITTED'
    return 'SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED'


def uncommitted_writes_query(
    credentials: DatabaseCredentials, schema: str
) -> tuple[str, list[str]]:
    """Return the query for how many open transactions have written and not committed.

    Parameters:
        credentials: How to reach the server.
        schema: The schema the writes are in.

    Returns:
        The query and its parameters: on MySQL the InnoDB transactions of sessions using
        the schema that modified a row; on PostgreSQL the other sessions whose
        transaction holds a transaction id, which a write assigns, and the lock a row's
        write takes on a table of the schema. A session's schema is not in its activity,
        and a transaction id alone is also held by a table's creation or by an
        automatic ``ANALYZE`` of any schema, neither of which has written a row.
    """
    if is_postgresql(credentials):
        return (
            'SELECT COUNT(DISTINCT a.pid) FROM pg_stat_activity a '
            'JOIN pg_locks l ON l.pid = a.pid '
            'JOIN pg_class c ON c.oid = l.relation '
            'JOIN pg_namespace n ON n.oid = c.relnamespace '
            'WHERE a.datname = current_database() AND a.backend_xid IS NOT NULL '
            'AND a.pid <> pg_backend_pid() '
            "AND l.locktype = 'relation' AND l.mode = 'RowExclusiveLock' AND l.granted "
            'AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database()) '
            'AND n.nspname = %s',
            [schema],
        )
    return (
        'SELECT COUNT(*) FROM information_schema.innodb_trx t JOIN '
        'information_schema.processlist p ON p.id = t.trx_mysql_thread_id '
        'WHERE p.db = %s AND t.trx_rows_modified > 0',
        [schema],
    )


def schema_sessions_query(credentials: DatabaseCredentials, schema: str) -> tuple[str, list[Any]]:
    """Return the query for how many server sessions are the import's on a schema.

    Parameters:
        credentials: How to reach the server.
        schema: The schema.

    Returns:
        The query and its parameters: on MySQL the sessions whose current database is
        the schema; on PostgreSQL, where a session's schema is not in its activity, the
        sessions of this database that name themselves as the import
        (`opus_import.importdb.postgresql.connection.APPLICATION_NAME`).
    """
    if is_postgresql(credentials):
        return (
            'SELECT COUNT(*) FROM pg_stat_activity '
            'WHERE datname = current_database() AND application_name = %s',
            [APPLICATION_NAME],
        )
    return 'SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE DB = %s', [schema]


def referenced_tables_query(credentials: DatabaseCredentials, table: str) -> str:
    """Return the query for the tables a table's foreign keys reference, in the
    connection's schema.

    Parameters:
        credentials: How to reach the server.
        table: The referencing table.

    Returns:
        The query, a row per referenced column: ``information_schema.KEY_COLUMN_USAGE``
        on MySQL, ``pg_constraint`` on PostgreSQL, whose ``information_schema`` names a
        foreign key's referenced table only through its unique constraint.
    """
    if _IDENTIFIER.match(table) is None:
        raise ValueError(f'{table!r} is not an OPUS identifier')
    if is_postgresql(credentials):
        return (
            'SELECT r.relname FROM pg_constraint c JOIN pg_class r ON r.oid = c.confrelid '
            'CROSS JOIN LATERAL unnest(c.confkey) '
            "WHERE c.contype = 'f' AND c.conrelid = to_regclass("
            f"quote_ident(current_schema()) || '.{table}')"
        )
    return (
        'SELECT REFERENCED_TABLE_NAME FROM information_schema.KEY_COLUMN_USAGE '
        f"WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = '{table}' "
        'AND REFERENCED_TABLE_NAME IS NOT NULL'
    )


def full_tables_query(credentials: DatabaseCredentials) -> str:
    """Return the query for the connection's schema's tables and views, with their kinds.

    Parameters:
        credentials: How to reach the server.

    Returns:
        ``SHOW FULL TABLES`` on MySQL; on PostgreSQL the same rows from
        ``information_schema``, each a name and ``BASE TABLE`` or ``VIEW``.
    """
    if is_postgresql(credentials):
        return (
            'SELECT table_name, table_type FROM information_schema.tables '
            'WHERE table_schema = current_schema()'
        )
    return 'SHOW FULL TABLES'


def session_lock_wait(credentials: DatabaseCredentials) -> str:
    """Return the expression of the session's own wait for a table lock.

    Parameters:
        credentials: How to reach the server.

    Returns:
        MySQL's ``lock_wait_timeout``, or PostgreSQL's ``lock_timeout``.
    """
    if is_postgresql(credentials):
        return "current_setting('lock_timeout')"
    return '@@SESSION.lock_wait_timeout'


def index_columns_query(credentials: DatabaseCredentials) -> str:
    """Return the query for every index column of a schema's tables.

    Parameters:
        credentials: How to reach the server.

    Returns:
        The query, taking the schema, a row per column of an index in its order: the
        table, the index (``PRIMARY`` for the primary key), whether it is not unique
        (1 or 0), and the column. On MySQL it reads ``information_schema.STATISTICS``; on
        PostgreSQL, whose ``information_schema`` has no index, ``pg_index``, leaving out
        an index any part of which is an expression, as the ``upper()`` twin the layout
        builds beside a key is.
    """
    if is_postgresql(credentials):
        return (
            "SELECT t.relname, CASE WHEN x.indisprimary THEN 'PRIMARY' ELSE i.relname END, "
            'CASE WHEN x.indisunique THEN 0 ELSE 1 END, a.attname '
            'FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid '
            'JOIN pg_class t ON t.oid = x.indrelid '
            'CROSS JOIN LATERAL unnest(x.indkey::int2[]) WITH ORDINALITY AS k(attnum, n) '
            'JOIN pg_attribute a ON a.attrelid = x.indrelid AND a.attnum = k.attnum '
            'WHERE t.relnamespace = to_regnamespace(quote_ident(%s)) '
            'AND k.n <= x.indnkeyatts AND NOT 0 = ANY (x.indkey::int2[]) '
            'ORDER BY t.relname, i.relname, k.n'
        )
    return (
        'SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, COLUMN_NAME FROM information_schema.STATISTICS '
        'WHERE TABLE_SCHEMA = %s ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX'
    )


def foreign_key_columns_query(credentials: DatabaseCredentials) -> str:
    """Return the query for every foreign key column of a schema's tables.

    Parameters:
        credentials: How to reach the server.

    Returns:
        The query, taking the schema, a row per column of a foreign key in its order:
        the table, the key, the column, the referenced table and the referenced column.
        On MySQL it reads ``information_schema.KEY_COLUMN_USAGE``; on PostgreSQL
        ``pg_constraint``.
    """
    if is_postgresql(credentials):
        return (
            'SELECT t.relname, c.conname, a.attname, r.relname, ra.attname '
            'FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid '
            'JOIN pg_class r ON r.oid = c.confrelid '
            'CROSS JOIN LATERAL unnest(c.conkey, c.confkey) WITH ORDINALITY AS k(attnum, refnum, n) '
            'JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum '
            'JOIN pg_attribute ra ON ra.attrelid = c.confrelid AND ra.attnum = k.refnum '
            "WHERE c.contype = 'f' AND t.relnamespace = to_regnamespace(quote_ident(%s)) "
            'ORDER BY t.relname, c.conname, k.n'
        )
    return (
        'SELECT TABLE_NAME, CONSTRAINT_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, '
        'REFERENCED_COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE '
        'WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL '
        'ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION'
    )


def string_columns_query(credentials: DatabaseCredentials) -> str:
    """Return the query for every string column of a schema, with its type and its class.

    Parameters:
        credentials: How to reach the server.

    Returns:
        The query, taking the schema, a row per column: the table, the column, its data
        type, and on MySQL its character set, on PostgreSQL its collation (empty for an
        enum, which has none).
    """
    if is_postgresql(credentials):
        return (
            "SELECT table_name, column_name, data_type, COALESCE(collation_name, '') "
            'FROM information_schema.columns WHERE table_schema = %s '
            "AND data_type IN ('character varying', 'text', 'USER-DEFINED')"
        )
    return (
        'SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, CHARACTER_SET_NAME '
        'FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s '
        'AND CHARACTER_SET_NAME IS NOT NULL'
    )


def checksum_query(credentials: DatabaseCredentials, table: str) -> str:
    """Return the query for a table's checksum, a row of its name and an integer.

    Parameters:
        credentials: How to reach the server.
        table: The table.

    Returns:
        ``CHECKSUM TABLE`` on MySQL; on PostgreSQL, which has none, the first 60 bits of
        the MD5 digest of the table's rows as text, in order, as an integer.
    """
    if is_postgresql(credentials):
        quoted = quote(credentials, table)
        return (
            f"SELECT '{table}', ('x' || substr(md5(COALESCE(string_agg(t::text, E'\\n' "  # nosec B608
            f"ORDER BY t::text), '')), 1, 15))::bit(60)::bigint FROM {quoted} AS t"
        )
    return f'CHECKSUM TABLE {quote(credentials, table)}'


def foreign_key_named_query(credentials: DatabaseCredentials, table: str) -> str:
    """Return the query for the names of a table's foreign keys, taking the schema.

    Parameters:
        credentials: How to reach the server.
        table: The table.

    Returns:
        The query: ``information_schema.REFERENTIAL_CONSTRAINTS`` on MySQL,
        ``pg_constraint`` on PostgreSQL.
    """
    if _IDENTIFIER.match(table) is None:
        raise ValueError(f'{table!r} is not an OPUS identifier')
    if is_postgresql(credentials):
        return (
            'SELECT c.conname FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid '
            "WHERE c.contype = 'f' AND t.relnamespace = to_regnamespace(quote_ident(%s)) "
            f"AND t.relname = '{table}'"
        )
    return (
        'SELECT CONSTRAINT_NAME FROM information_schema.REFERENTIAL_CONSTRAINTS '
        f"WHERE CONSTRAINT_SCHEMA = %s AND TABLE_NAME = '{table}'"
    )


def index_on_column_query(credentials: DatabaseCredentials, table: str, column: str) -> str:
    """Return the query for the names of the indexes of a table that hold a column, taking
    the schema.

    Parameters:
        credentials: How to reach the server.
        table: The table.
        column: The column.

    Returns:
        The query: every index holding the column, from ``information_schema.STATISTICS``,
        on MySQL; on PostgreSQL, from ``pg_index``, the plain index of that column alone
        and then its ``upper()`` twin, which the layout builds in the same statement.
    """
    if _IDENTIFIER.match(table) is None or _IDENTIFIER.match(column) is None:
        raise ValueError(f'{table!r} or {column!r} is not an OPUS identifier')
    if is_postgresql(credentials):
        return (
            'SELECT i.relname FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid '
            'JOIN pg_class t ON t.oid = x.indrelid '
            f"JOIN pg_attribute a ON a.attrelid = t.oid AND a.attname = '{column}' "
            'WHERE t.relnamespace = to_regnamespace(quote_ident(%s)) '
            f"AND t.relname = '{table}' AND x.indnatts = 1 AND NOT x.indisunique "
            'AND (x.indkey[0] = a.attnum OR (x.indkey[0] = 0 AND EXISTS (SELECT FROM pg_depend d '
            "WHERE d.classid = 'pg_class'::regclass AND d.objid = x.indexrelid "
            'AND d.refobjid = t.oid AND d.refobjsubid = a.attnum))) '
            'ORDER BY x.indkey[0] = 0, i.relname'
        )
    return (
        'SELECT INDEX_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = %s '
        f"AND TABLE_NAME = '{table}' AND COLUMN_NAME = '{column}'"
    )


def drop_foreign_key(credentials: DatabaseCredentials, table: str, name: str) -> str:
    """Return the statement that drops a table's foreign key.

    Parameters:
        credentials: How to reach the server.
        table: The table.
        name: The key.

    Returns:
        ``DROP FOREIGN KEY`` on MySQL, ``DROP CONSTRAINT`` on PostgreSQL.
    """
    kind = 'CONSTRAINT' if is_postgresql(credentials) else 'FOREIGN KEY'
    return f'ALTER TABLE {quote(credentials, table)} DROP {kind} {quote(credentials, name)}'


def drop_index(credentials: DatabaseCredentials, table: str, name: str) -> str:
    """Return the statement that drops a table's index.

    Parameters:
        credentials: How to reach the server.
        table: The table.
        name: The index.

    Returns:
        ``ALTER TABLE ... DROP KEY`` on MySQL; ``DROP INDEX`` on PostgreSQL, where an
        index is named in its schema rather than its table.
    """
    if is_postgresql(credentials):
        return f'DROP INDEX {quote(credentials, name)}'
    return f'ALTER TABLE {quote(credentials, table)} DROP KEY {quote(credentials, name)}'


def drop_table_statements(credentials: DatabaseCredentials, table: str) -> list[str]:
    """Return the statements that drop a packaged table, if it exists, as the import
    leaves no trace of it.

    Parameters:
        credentials: How to reach the server.
        table: The table, which has a packaged schema.

    Returns:
        ``DROP TABLE IF EXISTS`` alone on MySQL; on PostgreSQL the same, then
        ``DROP TYPE IF EXISTS`` for the enum type the layout makes for each ``enum``
        column (`opus_import.importdb.pg_layout.names.enum_type_name`), which a dropped
        table leaves behind and the table's next creation would find in its way.
    """
    if _IDENTIFIER.match(table) is None:
        raise ValueError(f'{table!r} is not an OPUS identifier')
    statements = [f'DROP TABLE IF EXISTS {table}']
    if is_postgresql(credentials):
        definition = packaged_table_definition(table)
        if definition is None:
            raise ValueError(f'{table!r} has no packaged schema')
        statements += [
            f'DROP TYPE IF EXISTS {quote(credentials, enum_type_name(table, entry.name))}'
            for entry in definition.entries
            if isinstance(entry, ColumnDefinition) and entry.field_type == 'enum'
        ]
    return statements
