"""The schema a web run on PostgreSQL serves: its admission, its state, and a copy's rows.

`benchmarks.web_postgresql.PostgresWeb` serves one of two kinds of schema, its **origin**:

- **A schema an import built** (`IMPORT_ORIGIN`): ``opus_import`` built it in a database
  of the harness's PostgreSQL server, as it would build the database a deploy serves. It is
  admitted when it holds one ``ready`` version row, which only an import that finished
  writes, and no completion record of a ``benchmarks.brand_copy`` load
  (`require_import_built`). It is served as the import and the server's own autovacuum
  left it: the harness runs no ``ANALYZE``, ``VACUUM``, ``CLUSTER`` or ``REINDEX`` on it,
  and saves and puts back none of its rows, as nothing puts back what a MySQL web run
  writes into the schema it serves.
- **A copy** (`COPY_ORIGIN`): a MySQL import that ``brand_copy load-postgresql
  --application-layout`` loaded, admitted against its verification
  (`benchmarks.web_postgresql.PostgresWeb.require_copy`). The rows a command writes into it
  are saved before its runs and put back when it ends (`SavedRows`).

Before a command's first run, on either kind, the served schema's physical state is read
from the catalog and the statistics views alone, with no table read (`schema_state`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import psycopg

from benchmarks.app_servers import ServerError
from benchmarks.bench_server import SCHEMA_ROW_READY_STATE, SCHEMA_VERSION_TABLE
from benchmarks.brand_copy import SAVED_MARK, SAVED_SUFFIX, read_postgres_completion
from opus_import.importdb.pg_layout.names import quote_identifier

if TYPE_CHECKING:
    from collections.abc import Sequence

#: The origin of a schema an import built in the server's database.
IMPORT_ORIGIN = 'import'

#: The origin of a copy of a MySQL import that ``brand_copy`` loaded.
COPY_ORIGIN = 'copy'

#: The tables whose rows a command on a copy saves before it runs and puts back when it
#: ends: those the application writes (its searches, its cart and its sessions) and the
#: version row the harness restamps. A table the copy lacks is left out.
SAVED_TABLES = ('user_searches', 'search_results', 'cart', 'django_session', SCHEMA_VERSION_TABLE)

#: The table of the saved schema holding each saved table's identity sequence and its
#: state, which putting the rows back sets again.
SAVED_SEQUENCES = 'bench_web_saved_sequences'

#: The longest name PostgreSQL keeps whole, in bytes; a longer one is cut short.
MAX_IDENTIFIER_BYTES = 63

#: What `schema_state` reads, summed over the schema's tables (``relkind`` ``r``): their
#: count; the bytes of their main forks, of their indexes, and of both with TOAST and the
#: free-space and visibility maps; the rows and pages the catalog last estimated, and the
#: pages marked all-visible; the live and dead rows the statistics views count; the tables
#: neither analyzed nor autoanalyzed since the statistics were last reset; and the tables
#: whose ``reltuples`` is unknown, never vacuumed or analyzed. Only the catalog, the
#: statistics views and the files' sizes are read.
STATE_QUERY = (
    'SELECT count(*), '
    "coalesce(sum(pg_relation_size(c.oid, 'main')), 0), "
    'coalesce(sum(pg_indexes_size(c.oid)), 0), '
    'coalesce(sum(pg_total_relation_size(c.oid)), 0), '
    'coalesce(sum(greatest(c.reltuples, 0)), 0), '
    'coalesce(sum(c.relpages), 0), '
    'coalesce(sum(c.relallvisible), 0), '
    'coalesce(sum(s.n_live_tup), 0), '
    'coalesce(sum(s.n_dead_tup), 0), '
    'count(*) FILTER (WHERE s.last_analyze IS NULL AND s.last_autoanalyze IS NULL), '
    'count(*) FILTER (WHERE c.reltuples < 0) '
    'FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace '
    'LEFT JOIN pg_stat_all_tables s ON s.relid = c.oid '
    "WHERE n.nspname = %s AND c.relkind = 'r'"
)

#: The names `schema_state` gives `STATE_QUERY`'s columns, in order.
STATE_COLUMNS = (
    'tables',
    'heap_bytes',
    'index_bytes',
    'total_bytes',
    'reltuples',
    'relpages',
    'relallvisible',
    'n_live_tup',
    'n_dead_tup',
    'tables_never_analyzed',
    'tables_without_reltuples',
)


def rows(
    connection: psycopg.Connection[Any], statement: str, parameters: Sequence[Any] = ()
) -> list[tuple[Any, ...]]:
    """Run one statement and return its rows.

    Parameters:
        connection: An open connection.
        statement: The SQL, with ``%s`` for each parameter.
        parameters: Its parameters.

    Returns:
        Every row, as tuples; empty for a statement that returns none.
    """
    cursor = connection.execute(statement, parameters)
    if cursor.description is None:
        return []
    return list(cursor.fetchall())


def qualified(schema: str, table: str) -> str:
    """Return a table's name qualified by its schema, both quoted.

    Parameters:
        schema: The schema.
        table: The table.

    Returns:
        ``"schema"."table"``, ready to name the table in a statement.
    """
    return f'{quote_identifier(schema)}.{quote_identifier(table)}'


def version_states(connection: psycopg.Connection[Any], schema: str) -> list[str] | None:
    """Read the states a schema's version rows hold.

    Parameters:
        connection: A connection to the schema's database.
        schema: The schema.

    Returns:
        Each row's state, or None when the schema has no version table.
    """
    found = rows(
        connection,
        'SELECT COUNT(*) FROM information_schema.tables '
        'WHERE table_schema = %s AND table_name = %s',
        [schema, SCHEMA_VERSION_TABLE],
    )
    if int(found[0][0]) == 0:
        return None
    table = qualified(schema, SCHEMA_VERSION_TABLE)
    return [str(state) for (state,) in rows(connection, f'SELECT state FROM {table}')]  # nosec B608 - quoted identifier


def require_import_built(
    connection: psycopg.Connection[Any], *, database: str, schema: str
) -> None:
    """Refuse a schema that is not one an import built and finished.

    Nothing is written.

    Parameters:
        connection: A connection to the database.
        database: The database, for the messages.
        schema: The schema.

    Raises:
        ServerError: If the database holds no such schema; if the schema holds the
            completion record a ``brand_copy`` load leaves, naming ``--copy``, which serves
            a copy; or if it has no version row, more than one, or one whose state is not
            ``ready``, since only an import that finished leaves one ``ready`` row.
    """
    found = rows(connection, 'SELECT COUNT(*) FROM pg_namespace WHERE nspname = %s', [schema])
    if int(found[0][0]) == 0:
        raise ServerError(
            f'database {database} holds no schema {schema}: name a schema an import built '
            'there with --schema'
        )
    if read_postgres_completion(connection, schema) is not None:
        raise ServerError(
            f'schema {schema} of database {database} holds a copy that brand_copy loaded, '
            "not a schema an import built: serve it with --copy DIR, the copy's dump "
            'directory holding its verification by python -m benchmarks.brand_copy verify'
        )
    states = version_states(connection, schema)
    if states is None or len(states) == 0:
        raise ServerError(
            f'schema {schema} of database {database} has no schema_version row, which only '
            'an import that finished writes'
        )
    if len(states) > 1:
        raise ServerError(
            f'schema {schema} of database {database} has {len(states)} schema_version rows, '
            'not one; no side would serve it'
        )
    if states[0] != SCHEMA_ROW_READY_STATE:
        raise ServerError(
            f'the version row of schema {schema} of database {database} is {states[0]!r}, '
            f'not {SCHEMA_ROW_READY_STATE!r}: its import has not finished'
        )


def schema_state(connection: psycopg.Connection[Any], schema: str) -> dict[str, Any]:
    """Read the physical state of a schema's tables, summed over them (`STATE_QUERY`).

    No table is read: only the catalog, the statistics views and the sizes of the files.

    Parameters:
        connection: A connection to the schema's database.
        schema: The schema.

    Returns:
        Each of `STATE_COLUMNS`, as an integer, and ``all_visible_fraction``, the pages
        marked all-visible over the pages, None when the catalog counts no page.
    """
    found = rows(connection, STATE_QUERY, [schema])[0]
    state: dict[str, Any] = {
        name: int(value) for name, value in zip(STATE_COLUMNS, found, strict=True)
    }
    pages = state['relpages']
    state['all_visible_fraction'] = None if pages == 0 else state['relallvisible'] / pages
    return state


def saved_schema_name(schema: str) -> str:
    """Name the schema a command saves a copy's rows into.

    Parameters:
        schema: The copy's schema.

    Returns:
        The name, `SAVED_SUFFIX` after the copy's.

    Raises:
        ServerError: If PostgreSQL would cut the name short.
    """
    name = f'{schema}{SAVED_SUFFIX}'
    if len(name.encode()) > MAX_IDENTIFIER_BYTES:
        raise ServerError(
            f'schema {name} is longer than PostgreSQL keeps ({MAX_IDENTIFIER_BYTES} bytes); '
            f'serve a copy with a shorter name'
        )
    return name


class SavedRows:
    """The rows of a copy that a command saves before its runs and puts back when it ends.

    Attributes:
        database: The database holding the copy.
        schema: The copy's schema.
        saved_schema: The schema `save_rows` saves the copy's rows into.
        restore_pending: Whether the saved schema holds rows not yet put back.
    """

    def __init__(self, *, database: str, schema: str) -> None:
        """Name the copy and its saved schema; nothing is connected.

        Parameters:
            database: The database holding the copy.
            schema: The copy's schema.

        Raises:
            ServerError: If the saved schema's name would be cut short.
        """
        self.database = database
        self.schema = schema
        self.saved_schema = saved_schema_name(schema)
        self.restore_pending = False
        self._saved_made = False

    def _qualified(self, table: str, schema: str | None = None) -> str:
        """Return a table's quoted name in the copy's schema, or in another.

        Parameters:
            table: The table.
            schema: Its schema; the copy's when None.

        Returns:
            Both, quoted.
        """
        return qualified(self.schema if schema is None else schema, table)

    def drop_leftover(self, connection: psycopg.Connection[Any]) -> bool:
        """Drop a saved schema an earlier command left, putting its rows back first.

        When its `SAVED_MARK` table holds a row, that command saved the copy's rows and
        ended before it put them back, so the copy holds what that command's runs wrote and
        the saved schema the only copy of the rows before them. They are put back first
        (`restore_rows`'s transaction), and the schema is dropped only once they are.

        Parameters:
            connection: A connection to the copy's database.

        Returns:
            Whether rows were put back.

        Raises:
            ServerError: Naming the schema, if it exists without the `SAVED_MARK` table, so
                that the harness did not make it, or if putting its rows back fails; either
                way it is left as it is.
        """
        found = rows(
            connection, 'SELECT COUNT(*) FROM pg_namespace WHERE nspname = %s', [self.saved_schema]
        )
        if int(found[0][0]) == 0:
            return False
        marked = rows(
            connection,
            'SELECT COUNT(*) FROM information_schema.tables '
            'WHERE table_schema = %s AND table_name = %s',
            [self.saved_schema, SAVED_MARK],
        )
        if int(marked[0][0]) == 0:
            raise ServerError(
                f'schema {self.saved_schema} of database {self.database} exists and the '
                f'harness did not make it (it holds no {SAVED_MARK} table): drop or rename '
                f'it to serve schema {self.schema}'
            )
        mark = self._qualified(SAVED_MARK, self.saved_schema)
        pending = int(rows(connection, f'SELECT COUNT(*) FROM {mark}')[0][0])  # nosec B608 - quoted identifier
        if pending > 0:
            try:
                self._put_back(connection)
            except psycopg.Error as err:
                raise ServerError(
                    f'schema {self.saved_schema} of database {self.database} holds the rows '
                    f'of schema {self.schema} that an earlier web run saved and did not put '
                    f'back, and putting them back failed ({err}): copy them from its tables '
                    f'into schema {self.schema}, then drop {self.saved_schema}'
                ) from err
        rows(connection, f'DROP SCHEMA {quote_identifier(self.saved_schema)} CASCADE')
        return pending > 0

    def _tables_present(self, connection: psycopg.Connection[Any], schema: str) -> list[str]:
        """Return the tables of `SAVED_TABLES` a schema holds, in that order.

        Parameters:
            connection: A connection to the copy's database.
            schema: The schema.

        Returns:
            Their names.
        """
        present = {
            str(name)
            for (name,) in rows(
                connection,
                'SELECT table_name FROM information_schema.tables WHERE table_schema = %s '
                "AND table_type = 'BASE TABLE' AND table_name = ANY(%s)",
                [schema, list(SAVED_TABLES)],
            )
        }
        return [table for table in SAVED_TABLES if table in present]

    def _sequences(self, connection: psycopg.Connection[Any], tables: Sequence[str]) -> list[str]:
        """Return the identity and serial sequences of the copy's tables.

        Parameters:
            connection: A connection to the copy's database.
            tables: The tables.

        Returns:
            Each sequence's name as ``pg_get_serial_sequence`` gives it, quoted and
            qualified, ready to name the sequence in a statement.
        """
        found = []
        for table in tables:
            for (name,) in rows(
                connection,
                'SELECT pg_get_serial_sequence(%s, column_name) FROM information_schema.columns '
                'WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position',
                [self._qualified(table), self.schema, table],
            ):
                if name is not None:
                    found.append(str(name))
        return found

    def save_rows(self, connection: psycopg.Connection[Any]) -> list[str]:
        """Save the rows of the copy's `SAVED_TABLES` into `saved_schema`.

        The schema is made, in one transaction with the empty, transactional `SAVED_MARK`
        table, so that a schema of its name without the mark is never the harness's; then a
        `SAVED_SEQUENCES` table, and a table like each of the copy's `SAVED_TABLES` (same
        columns in the same order, and nothing else). Then, in one transaction, each
        table's rows are copied into its like, each identity sequence's state into
        `SAVED_SEQUENCES`, and a row into the mark; `restore_pending` is set once it has
        committed. Call `drop_leftover` first.

        Parameters:
            connection: A connection to the copy's database.

        Returns:
            The tables saved.
        """
        saved = quote_identifier(self.saved_schema)
        tables = self._tables_present(connection, self.schema)
        with connection.transaction():
            rows(connection, f'CREATE SCHEMA {saved}')
            rows(
                connection,
                f'CREATE TABLE {self._qualified(SAVED_MARK, self.saved_schema)} (id integer)',
            )
        # Named as soon as it exists, so that a failure below still has it dropped.
        self._saved_made = True
        sequences_table = self._qualified(SAVED_SEQUENCES, self.saved_schema)
        rows(
            connection,
            f'CREATE TABLE {sequences_table} (sequence_name text NOT NULL, '
            'last_value bigint NOT NULL, is_called boolean NOT NULL)',
        )
        for table in tables:
            rows(
                connection,
                f'CREATE TABLE {self._qualified(table, self.saved_schema)} '
                f'(LIKE {self._qualified(table)})',
            )
        sequences = self._sequences(connection, tables)
        with connection.transaction():
            for table in tables:
                rows(
                    connection,
                    f'INSERT INTO {self._qualified(table, self.saved_schema)} '  # nosec B608 - quoted identifiers
                    f'SELECT * FROM {self._qualified(table)}',
                )
            for sequence in sequences:
                rows(
                    connection,
                    # The name is the server's own, quoted by pg_get_serial_sequence.
                    f'INSERT INTO {sequences_table} '  # nosec B608 - quoted identifiers
                    f'SELECT %s, last_value, is_called FROM {sequence}',
                    [sequence],
                )
            rows(
                connection,
                f'INSERT INTO {self._qualified(SAVED_MARK, self.saved_schema)} VALUES (1)',  # nosec B608 - quoted identifier
            )
        self.restore_pending = True
        return tables

    def restore_rows(self, connection: psycopg.Connection[Any]) -> None:
        """Put back the rows `save_rows` saved, then drop the saved schema.

        Parameters:
            connection: A connection to the copy's database.

        Raises:
            ServerError: Naming the saved schema, when its rows could not be put back; it
                is kept, holding the only copy of the copy's rows, and the next command on
                the copy puts them back (`drop_leftover`).
        """
        if not self._saved_made:
            return
        if self.restore_pending:
            try:
                self._put_back(connection)
            except psycopg.Error as err:
                raise ServerError(
                    f'schema {self.saved_schema} of database {self.database} is kept: it '
                    f'holds the only copy of the rows of schema {self.schema} that the runs '
                    f'changed, and putting them back failed ({err}); the next web run on the '
                    'copy puts them back'
                ) from err
        rows(connection, f'DROP SCHEMA {quote_identifier(self.saved_schema)} CASCADE')
        self._saved_made = False

    def _put_back(self, connection: psycopg.Connection[Any]) -> None:
        """Replace the copy's rows of each saved table with the saved ones, atomically.

        In one transaction, which is rolled back if a statement fails: every saved table
        of the copy is emptied, each is filled from its saved rows with their own ids, each
        identity sequence is set back to its saved state, and the mark is emptied. Each
        table is then analyzed, as the copy's load left it. `restore_pending` is cleared
        once the transaction has committed.

        Parameters:
            connection: A connection to the copy's database.

        Raises:
            psycopg.Error: If the transaction failed; the rows are where they were.
            ServerError: If the rows were put back and analyzing a table failed; the
                saved schema's mark is empty, so the next web run on the copy drops it.
        """
        tables = self._tables_present(connection, self.saved_schema)
        sequences_table = self._qualified(SAVED_SEQUENCES, self.saved_schema)
        with connection.transaction():
            if len(tables) > 0:
                targets = ', '.join(self._qualified(table) for table in tables)
                rows(connection, f'TRUNCATE {targets}')
            for table in tables:
                rows(
                    connection,
                    f'INSERT INTO {self._qualified(table)} OVERRIDING SYSTEM VALUE '  # nosec B608 - quoted identifiers
                    f'SELECT * FROM {self._qualified(table, self.saved_schema)}',
                )
            rows(
                connection,
                'SELECT setval(sequence_name::regclass, last_value, is_called) '  # nosec B608 - quoted identifier
                f'FROM {sequences_table}',
            )
            rows(connection, f'DELETE FROM {self._qualified(SAVED_MARK, self.saved_schema)}')  # nosec B608 - quoted identifier
        self.restore_pending = False
        for table in tables:
            try:
                rows(connection, f'ANALYZE {self._qualified(table)}')
            except psycopg.Error as err:
                raise ServerError(
                    f'the rows of schema {self.schema} were put back from schema '
                    f'{self.saved_schema}, but analyzing {table} failed ({err}); the saved '
                    'schema holds nothing left to put back, and the next web run on the copy '
                    'drops it'
                ) from err
