"""How the PostgreSQL brand creates, drops, renames, analyzes and settles a table, and the view.

`PostgreSQLDDL` sends the statements the PostgreSQL layout renders
(`opus_import.importdb.pg_layout`), so that every object it creates has the type, the
name and the definition the layout gives it:

- A table is created from its definition laid out in the application layout
  (`opus_import.importdb.pg_layout.schema_files.described_table_layout`): its enum types,
  the table with its primary key, then the indexes, ``upper()`` twins and foreign keys of
  the keys it is created with (`opus_import.importdb.pg_layout.schema_files.created_layout`).
  The ICU collation the layout gives text columns is created first when the schema lacks
  it, so the first table that needs it creates it. Creations in one schema are serialized
  by a transaction-level advisory lock, so two processes creating one table, or one
  enum type, never race; with ``if_not_exists`` the table's statements run only when the
  table is absent once the lock is held.
- A table is dropped with its enum types, which PostgreSQL keeps apart from the table;
  its sequence, indexes and constraints go with it.
- PostgreSQL renames none of a table's objects with it, so a rename renames each object
  the layout names from the table's name to its name under the new one
  (`opus_import.importdb.pg_layout.layout.renamed_objects`), in the one transaction that
  renames every table of the set. A foreign key into a renamed table is named from the
  table it is on and follows the renamed table by its identity. Before anything is
  renamed, each table's objects in the catalog are compared with the ones its layout
  gives it, and a table that differs -- one not built from these table schemas -- is
  refused, naming what differs.
- ``obs_general`` is the view the layout gives, replaced in place, with the served
  generation's condition when one is given. Its statement first takes the lock that
  serializes the creation of tables, so two processes creating the view in a schema
  that lacks it never race: PostgreSQL's ``CREATE OR REPLACE VIEW`` creates the
  view's row type, and of two creating one view at once, one fails.
- A table is analyzed by ``ANALYZE``, and settled for reading by ``VACUUM (ANALYZE)``:
  PostgreSQL's reads depend on the statistics and on the visibility map, since an
  index-only scan reads a row's table page unless the map marks the page all-visible,
  and a vacuum is what marks it.

Every statement but the vacuum runs in a transaction of its own, which PostgreSQL's DDL
is part of; ``VACUUM`` runs in none, so it is sent with the connection in autocommit
(`PostgreSQLDDL._autocommit_with_no_lock_limit`). The session's ``lock_timeout`` bounds
a wait for a row lock as InnoDB's lock wait does, but MySQL bounds a wait for a table's
metadata lock by ``lock_wait_timeout``, a year by default: so each statement here that
waits for a table's lock lifts the limit for its own transaction (`lock_wait_lifted`),
or for the session while the vacuum runs, except a rename and a bounded re-creation of
the view, whose every attempt waits the caller's bound and no longer
(`PostgreSQLDDL._execute_waiting_for_locks`).
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from opus_import import generations, importdb
from opus_import.importdb.definition import table_definition
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.pg_layout.layout import (
    RenamedKind,
    named_objects,
    renamed_objects,
    view_layout,
)
from opus_import.importdb.pg_layout.names import qualified, quote_literal
from opus_import.importdb.pg_layout.schema_files import (
    created_layout,
    described_table_layout,
    described_view,
)
from opus_import.importdb.pg_layout.statements import (
    create_statements,
    foreign_keys_statement,
    index_statement,
    rename_statement,
    view_statement,
)
from opus_import.importdb.postgresql.connection import (
    SQLSTATE_DEADLOCK_DETECTED,
    SQLSTATE_LOCK_NOT_AVAILABLE,
)
from opus_import.importdb.postgresql.locks import (
    LOCK_TIMEOUT_QUERY,
    NO_LOCK_TIMEOUT,
    PostgreSQLLocks,
    advisory_lock_key,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from opus_import.importdb.definition import TableDefinition
    from opus_import.importdb.pg_layout.layout import TableLayout
    from opus_import.importdb.super import SchemaColumn
    from opus_import.table_keys import TableKey

#: The statement that lifts ``lock_timeout`` until the transaction ends.
LIFT_LOCK_TIMEOUT = 'SET LOCAL lock_timeout = 0'

#: The statement that gives ``lock_timeout`` back the session's own value, which the
#: connection set at its start, for the rest of the transaction.
RESTORE_LOCK_TIMEOUT = 'SET LOCAL lock_timeout TO DEFAULT'

#: The statement that gives ``lock_timeout`` a value for the rest of the session.
SESSION_LOCK_TIMEOUT_STATEMENT = "SELECT set_config('lock_timeout', %s, false)"

#: What `opus_import.importdb.lock_name` is given, beside the schema, for the lock that
#: serializes the creation of tables, and of the ``obs_general`` view, in a schema.
CREATE_TABLE_LOCK = 'create_table'

#: What ``information_schema.tables`` calls a view.
VIEW_TABLE_TYPE = 'VIEW'

#: The dollar-quote tag of the block that creates a table only when it is absent.
_CREATE_BLOCK_TAG = '$create_table$'

#: The query for the enum types of a table's columns that are in the table's schema, in
#: column order; the parameters are the schema and the table.
ENUM_TYPES_QUERY = (
    'SELECT t.typname FROM pg_attribute AS a '
    'JOIN pg_class AS c ON c.oid = a.attrelid '
    'JOIN pg_namespace AS n ON n.oid = c.relnamespace '
    'JOIN pg_type AS t ON t.oid = a.atttypid AND t.typnamespace = n.oid '
    'WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped '
    "AND t.typtype = 'e' "
    'ORDER BY a.attnum'
)

#: The query for the objects of one table that a rename may rename, its indexes, its
#: foreign keys, the sequences it owns and the enum types of its columns, each as the
#: kind `opus_import.importdb.pg_layout.layout.RenamedKind` names and its name, with the
#: table itself as ``TABLE`` when it exists. Each parameter is the table's qualified name.
TABLE_OBJECTS_QUERY = (
    "SELECT 'TABLE', c.relname FROM pg_class AS c WHERE c.oid = to_regclass(%s) "
    'UNION ALL '
    "SELECT 'INDEX', i.relname FROM pg_index AS x JOIN pg_class AS i ON i.oid = x.indexrelid "
    'WHERE x.indrelid = to_regclass(%s) '
    'UNION ALL '
    "SELECT 'CONSTRAINT', k.conname FROM pg_constraint AS k "
    "WHERE k.conrelid = to_regclass(%s) AND k.contype = 'f' "
    'UNION ALL '
    "SELECT 'SEQUENCE', s.relname FROM pg_depend AS d JOIN pg_class AS s ON s.oid = d.objid "
    "WHERE d.refobjid = to_regclass(%s) AND d.classid = 'pg_class'::regclass "
    "AND d.deptype IN ('a', 'i') AND s.relkind = 'S' "
    'UNION ALL '
    "SELECT DISTINCT 'TYPE', t.typname FROM pg_attribute AS a "
    'JOIN pg_type AS t ON t.oid = a.atttypid '
    'WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped '
    "AND t.typtype = 'e'"
)

#: The SQLSTATE of ``CREATE OR REPLACE VIEW`` refused because the new view drops, renames
#: or retypes a column the old one has.
SQLSTATE_INVALID_TABLE_DEFINITION = '42P16'

#: The SQLSTATEs of an attempt that waited too long for a lock, or was chosen to end a
#: deadlock with a reader, which a later attempt may get past.
_LOCK_WAIT_SQLSTATES = frozenset({SQLSTATE_LOCK_NOT_AVAILABLE, SQLSTATE_DEADLOCK_DETECTED})


def lock_wait_lifted(statements: Sequence[str]) -> str:
    """Return statements as one, sent in one transaction, with ``lock_timeout`` lifted.

    Parameters:
        statements: The statements, which carry no parameters.

    Returns:
        `LIFT_LOCK_TIMEOUT`, the statements and `RESTORE_LOCK_TIMEOUT`, separated by
        semicolons, so that each waits for its table's lock as MySQL's DDL does and a
        caller's transaction gets its limit back.
    """
    return ';\n'.join([LIFT_LOCK_TIMEOUT, *statements, RESTORE_LOCK_TIMEOUT])


def lock_wait_bounded(cmd: str, seconds: int) -> str:
    """Return a statement preceded by a ``lock_timeout`` of some seconds for its transaction.

    Parameters:
        cmd: The statement, or statements separated by semicolons.
        seconds: How long each lock it waits for may be waited for.

    Returns:
        ``SET LOCAL lock_timeout`` in milliseconds, then the statement.
    """
    return f'SET LOCAL lock_timeout = {int(seconds) * 1000};\n{cmd}'


class PostgreSQLDDL(PostgreSQLLocks):
    """Tables and the ``obs_general`` view, created, dropped and renamed as the layout gives."""

    def _qualified_table(self, table_name: str) -> str:
        """Return a table's name qualified by the schema, having refused an unsafe one.

        Parameters:
            table_name: The table, ``obs_general`` naming ``obs_general_rows``.

        Returns:
            The schema and the table, each quoted.

        Raises:
            ImportDBError: If the name is not a safe identifier (`quote_identifier`).
        """
        self.quote_identifier(table_name)
        return qualified(self.db_schema, generations.physical_table_name(table_name))

    def _creation_lock_statement(self) -> str:
        """Return the statement that takes the lock serializing creations in the schema.

        Returns:
            ``pg_advisory_xact_lock`` of the key of `CREATE_TABLE_LOCK`'s name for the
            schema, which holds the lock until the transaction ends.
        """
        lock = advisory_lock_key(importdb.lock_name(self.db_schema, CREATE_TABLE_LOCK))
        return f'SELECT pg_advisory_xact_lock({lock})'

    def _table_layout(self, definition: TableDefinition) -> TableLayout:
        """Return a table's layout, having refused a name the server would cut.

        Parameters:
            definition: The table's definition.

        Returns:
            Its layout (`described_table_layout`).

        Raises:
            ImportDBError: If the table's name is not a safe identifier
                (`quote_identifier`).
            ValueError: If the definition cannot be laid out.
        """
        self.quote_identifier(definition.name)
        return described_table_layout(definition)

    def _create_table_statement(
        self, definition: TableDefinition, keys: Sequence[TableKey], *, if_not_exists: bool
    ) -> str:
        """Return the statements that create a table as the layout gives it, as one.

        Parameters:
            definition: The table.
            keys: The keys it is created with.
            if_not_exists: True to leave alone a table of that name the schema has.

        Returns:
            `lock_wait_lifted` of: the advisory lock that serializes creations in the
            schema; ``CREATE COLLATION IF NOT EXISTS`` for each collation the layout
            creates and the table uses; then the layout's statements
            (`opus_import.importdb.pg_layout.statements`) -- its enum types and the table,
            then each index and twin, then one ``ALTER TABLE`` adding the foreign keys,
            checked -- inside a ``DO`` block that runs them only when ``to_regclass``
            finds no table of the name, when ``if_not_exists`` asks for it.

        Raises:
            ImportDBError: If the table's name is not a safe identifier.
            ValueError: If the definition cannot be laid out, or a key has no object in
                the layout.
        """
        schema = self.db_schema
        layout = created_layout(self._table_layout(definition), definition, keys)
        collations = sorted(
            {
                column.collation
                for column in layout.columns
                if column.collation is not None and column.collation.created
            },
            key=lambda collation: collation.name,
        )
        table = create_statements(schema, layout)
        table += [
            index_statement(schema, layout.name, index)
            for index in (*layout.indexes, *layout.upper_twins)
        ]
        foreign = foreign_keys_statement(schema, layout, validated=True)
        if foreign is not None:
            table.append(foreign)
        if if_not_exists:
            body = ';\n'.join(table)
            if _CREATE_BLOCK_TAG in body:
                raise ValueError(f'{definition.name}: a statement holds {_CREATE_BLOCK_TAG}')
            absent = f'to_regclass({quote_literal(qualified(schema, layout.name))}) IS NULL'
            table = [
                f'DO {_CREATE_BLOCK_TAG} BEGIN IF {absent} THEN\n{body};\n'
                f'END IF; END {_CREATE_BLOCK_TAG}'
            ]
        return lock_wait_lifted(
            [
                self._creation_lock_statement(),
                *(
                    collation.create_statement(schema, if_not_exists=True)
                    for collation in collations
                ),
                *table,
            ]
        )

    def _drop_table_statement(self, table_name: str) -> str:
        """Return the statements that drop a table and its enum types, as one.

        ``obs_general``'s view is dropped first (`drop_obs_general_view`), since it reads
        the table.

        Parameters:
            table_name: The table, which exists.

        Returns:
            `lock_wait_lifted` of ``DROP TABLE``, then ``DROP TYPE`` for each enum type of
            its columns (`ENUM_TYPES_QUERY`).

        Raises:
            ImportDBError: If the server rejects a statement or the query.
        """
        table = self._qualified_table(table_name)
        if table_name == generations.OBS_GENERAL_VIEW:
            self.drop_obs_general_view()
        name = generations.physical_table_name(table_name)
        types = self._execute_and_fetchall(
            ENUM_TYPES_QUERY, '_drop_table_statement', [self.db_schema, name]
        )
        return lock_wait_lifted(
            [
                f'DROP TABLE {table}',
                *(f'DROP TYPE {qualified(self.db_schema, str(row[0]))}' for row in types),
            ]
        )

    def _rename_tables_statement(
        self,
        renames: Sequence[tuple[str, str]],
        schemas: Mapping[str, Sequence[SchemaColumn]],
    ) -> str:
        """Return the statements that rename tables and every object named from them, as one.

        Each table is laid out from its schema under its old name and under its new one,
        and each object whose name the layout takes from the table's is renamed from the
        one to the other (`opus_import.importdb.pg_layout.layout.renamed_objects`), right
        after the table, so that a later pair finds each name the earlier ones freed.

        Parameters:
            renames: ``(from, to)`` table names, in the order they apply.
            schemas: Each renamed table's schema, by the name it is renamed from.

        Returns:
            Every rename (`opus_import.importdb.pg_layout.statements.rename_statement`),
            in order, separated by semicolons.

        Raises:
            ImportDBError: If a name is not a safe identifier, or a table's objects are not
                the ones its layout gives it (`_check_table_objects`).
            ValueError: If ``schemas`` lacks a renamed table's schema, or a schema cannot
                be laid out.
        """
        statements: list[str] = []
        produced: set[str] = set()
        for old, new in renames:
            schema = schemas.get(old)
            if schema is None:
                raise ValueError(f'No schema is given for {old}, which is renamed to {new}')
            old_layout = self._table_layout(table_definition(old, schema))
            new_layout = self._table_layout(table_definition(new, schema))
            if old not in produced:
                self._check_table_objects(old, old_layout)
            produced.add(new)
            statements += [
                rename_statement(self.db_schema, new_layout.name, renamed)
                for renamed in renamed_objects(old_layout, new_layout)
            ]
        return ';\n'.join(statements)

    def _check_table_objects(self, table_name: str, layout: TableLayout) -> None:
        """Refuse to rename a table whose objects are not the ones its layout gives it.

        A rename renames each object by the name the layout gives it, so a table built
        from other table schemas -- with a key this release's schemas lack, or without one
        they have -- would be left with objects named from its old name, or the rename
        would fail part way. A table the catalog does not hold is left for the rename to
        report.

        Parameters:
            table_name: The table, as the caller names it.
            layout: Its layout under that name.

        Raises:
            ImportDBError: If the table's objects differ, naming the table and each
                missing and unexpected object; nothing has been renamed.
        """
        name = qualified(self.db_schema, layout.name)
        rows = self._execute_and_fetchall(TABLE_OBJECTS_QUERY, 'rename_tables', [name] * 5)
        found = {(str(kind), str(object_name)) for kind, object_name in rows}
        if (RenamedKind.TABLE.value, layout.name) not in found:
            return
        found.discard((RenamedKind.TABLE.value, layout.name))
        expected = {(kind.value, object_name) for kind, object_name in named_objects(layout)}
        if found == expected:
            return
        differences = [
            *(f'missing {kind} {object_name}' for kind, object_name in sorted(expected - found)),
            *(f'unexpected {kind} {object_name}' for kind, object_name in sorted(found - expected)),
        ]
        message = (
            f'Table "{table_name}" does not hold the objects its table schema gives it '
            f"({'; '.join(differences)}): it was not built from this release's table "
            'schemas, so its objects cannot be renamed with it; nothing was renamed'
        )
        self._log_failure(message)
        raise ImportDBError(message)

    def _execute_waiting_for_locks(
        self, cmd: str, what: str, *, lock_wait_timeout_s: int, attempts: int
    ) -> None:
        """Run DDL with a bounded wait for each lock it needs, retried.

        Each attempt is one transaction whose ``lock_timeout`` is ``lock_wait_timeout_s``
        (`lock_wait_bounded`), so a statement waiting behind a reader's transaction does
        not in turn hold up every reader queued behind it for longer. An attempt that
        waited too long, or that the server ended to break a deadlock with a reader, is
        rolled back whole, logged at info level and tried again.

        Parameters:
            cmd: The statement, or statements separated by semicolons.
            what: What the log and the failure call it.
            lock_wait_timeout_s: How long one attempt waits for each lock.
            attempts: How many times to try before the wait is a failure, at least 1.

        Raises:
            ImportDBError: If the server rejects the statement, or every attempt waited
                too long.
        """
        bounded = lock_wait_bounded(cmd, lock_wait_timeout_s)
        for attempt in range(1, attempts + 1):
            try:
                # A timed-out attempt is read here, and logged by what comes of it.
                self._run(bounded, failure=None, mutates=True)
                return
            except ImportDBError as e:
                waited = self._sqlstate(e) in _LOCK_WAIT_SQLSTATES
                if waited and attempt < attempts:
                    self.logger.log(
                        'info',
                        f'  {what} waited {lock_wait_timeout_s} s for a lock '
                        f'(attempt {attempt} of {attempts}); trying again',
                    )
                    continue
                if waited:
                    self._log_failure(
                        f'{what} waited {lock_wait_timeout_s} s for a lock {attempts} '
                        'times, each time behind a transaction reading the table; '
                        f'nothing was changed: {e}'
                    )
                else:
                    self._log_failure(f'Failed in {what}: {e}')
                raise

    def _analyze_table_statement(self, table_name: str) -> str:
        """Return ``ANALYZE``, which recomputes a table's statistics, with no lock limit.

        Parameters:
            table_name: The table.

        Returns:
            `lock_wait_lifted` of ``ANALYZE``.
        """
        return lock_wait_lifted([f'ANALYZE {self._qualified_table(table_name)}'])

    def _settle_table(self, table_name: str) -> None:
        """Send ``VACUUM (ANALYZE)``, which marks the table's pages all-visible and analyzes it.

        The vacuum marks each page whose rows every transaction sees all-visible in the
        visibility map, so that an index-only scan reads no table page for it, and then
        recomputes the statistics as ``ANALYZE`` does. It is sent with the connection in
        autocommit and with no lock limit (`_autocommit_with_no_lock_limit`), and waits for
        the table's lock as ``ANALYZE`` does. The lock it takes leaves the table's readers and
        writers free, and it rewrites nothing.

        Parameters:
            table_name: The table, ``obs_general`` naming ``obs_general_rows``.

        Raises:
            ImportDBError: If the server rejects a statement, logged.
        """
        cmd = f'VACUUM (ANALYZE) {self._qualified_table(table_name)}'
        failure = f'Failed to settle table "{table_name}"'
        with self._autocommit_with_no_lock_limit(failure):
            self._run(cmd, failure=failure, mutates=True)

    @contextlib.contextmanager
    def _autocommit_with_no_lock_limit(self, failure: str) -> Iterator[None]:
        """Run the body's statements in autocommit, each waiting as long as its locks take.

        ``VACUUM`` runs in no transaction block, which psycopg opens before a statement
        outside autocommit, and in no string of several statements, so its lock limit
        cannot be lifted in its own transaction as `lock_wait_lifted` lifts it. The
        session's ``lock_timeout`` is read and set to no limit for the session, in one
        transaction that commits, and the connection is put in autocommit. However the
        body ends, the connection then leaves autocommit and ``lock_timeout`` gets back the
        value read, so the session is as it was; when that fails after the body has
        failed, the body's failure is raised with the other noted on it. A read-only run
        changes neither, since its body sends nothing.

        Parameters:
            failure: What failed, for the fatal line of a failure here or in the body.

        Yields:
            Nothing; the body runs in autocommit, with no lock limit.

        Raises:
            ImportDBError: If the server rejects a statement here, or psycopg refuses to
                change autocommit, logged.
        """
        if self.read_only:
            yield
            return
        with self._statements(failure), self.conn.cursor() as cur:
            self._execute(LOCK_TIMEOUT_QUERY, cur=cur)
            previous = cur.fetchall()[0][0]
            self._execute(SESSION_LOCK_TIMEOUT_STATEMENT, [NO_LOCK_TIMEOUT], cur=cur)
        autocommit = self.conn.autocommit

        def restore() -> None:
            try:
                with self._statements(failure, commit=False):
                    self.conn.autocommit = autocommit
            finally:
                self._run(SESSION_LOCK_TIMEOUT_STATEMENT, [previous], failure=failure)

        with self._restoring(restore):
            with self._statements(failure, commit=False):
                self.conn.autocommit = True
            yield

    def create_obs_general_view(
        self,
        schema: Sequence[SchemaColumn],
        served: int | None = None,
        *,
        lock_wait_timeout_s: int | None = None,
        attempts: int = 1,
    ) -> None:
        """Create, or replace, ``obs_general`` as the view of the served generation.

        The view is the layout's (`opus_import.importdb.pg_layout.schema_files.described_view`),
        replaced in place: while a generation is pending, or retired rows wait for the
        purge, it selects the rows in the served generation, which it names as a number
        (`opus_import.generations.in_generation_condition` with the number in place of
        each placeholder); otherwise every row. The statement's transaction first takes
        the lock that serializes creations in the schema (`_creation_lock_statement`), so
        that of several connections creating the view at once each creates or replaces
        it in turn. Replacing the view then takes its own lock, which waits for every
        transaction that has read it to end; ``lock_wait_timeout_s`` bounds each wait, as
        a swap's rename does (`_execute_waiting_for_locks`).

        Parameters:
            schema: ``obs_general``'s table schema, whose columns, less the generation
                columns, the view lists.
            served: The served generation, when the view must hide the rows of others;
                None for a view of every row.
            lock_wait_timeout_s: How long one attempt waits for each of the two locks, or
                None for no limit, as for a view no request reads yet.
            attempts: How many times to try before a bounded wait is a failure.

        Raises:
            ImportDBError: If the server rejects the statement, or every bounded attempt
                waited too long; when the server will not replace the view in place
                because its columns differ, the message says so.
            ValueError: If ``attempts`` is less than 1, before anything is changed.
        """
        if attempts < 1:
            raise ValueError(f'attempts must be at least 1, not {attempts}')
        with self._operation('create_obs_general_view'):
            view = described_view(generations.OBS_GENERAL_VIEW, schema)
            # described_view describes obs_general's view for obs_general's name.
            assert view is not None
            condition = None
            if served is not None:
                condition = generations.in_generation_condition(
                    self.quote_identifier, generations.OBS_GENERAL_ROWS
                ).replace('%s', str(int(served)))
            statements = [
                self._creation_lock_statement(),
                view_statement(
                    self.db_schema, view_layout(view), replace=True, condition=condition
                ),
            ]
            try:
                if lock_wait_timeout_s is not None and not self.read_only:
                    self._execute_waiting_for_locks(
                        ';\n'.join(statements),
                        'CREATE VIEW obs_general',
                        lock_wait_timeout_s=lock_wait_timeout_s,
                        attempts=attempts,
                    )
                    return
                self._run(
                    lock_wait_lifted(statements),
                    failure='Failed to create the view "obs_general"',
                    mutates=True,
                )
            except ImportDBError as e:
                if self._sqlstate(e) != SQLSTATE_INVALID_TABLE_DEFINITION:
                    raise
                message = (
                    'The view "obs_general" cannot be replaced in place: PostgreSQL '
                    'replaces a view only when the new one keeps each column of the old, '
                    'in its place and with its type, and the one in the schema was not '
                    "made from this release's obs_general table schema; nothing was "
                    f'changed: {e}'
                )
                self._log_failure(message)
                raise ImportDBError(message) from e

    def drop_obs_general_view(self) -> None:
        """Drop the ``obs_general`` view, if the schema has it.

        Raises:
            ImportDBError: If the server rejects a statement.
        """
        if self._obs_general_type() != VIEW_TABLE_TYPE:
            return
        view = qualified(self.db_schema, generations.OBS_GENERAL_VIEW)
        self._run(
            lock_wait_lifted([f'DROP VIEW {view}']),
            failure='Failed to drop the view "obs_general"',
            mutates=True,
        )
