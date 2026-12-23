"""How the PostgreSQL brand carries the web application's sessions and carts across schemas.

`PostgreSQLSessions.carry_over_sessions` replaces a schema's ``django_session`` and ``cart``
rows with another schema's. On MySQL the source is another database on the same server;
on PostgreSQL it is another schema of the connection's own database: the
configuration names one database and a schema per OPUS database in it, and a statement
reaches no other database. A source the database lacks fails the first read, before
anything is written, as a source without the tables does.

The comparisons across the two schemas name their collation, since each schema's text
columns may have a collation of their own: a session's key is compared by its bytes, and
an OPUS ID by its bytes folded to upper case, so that the two schemas' OPUS IDs compare
without regard to case on both brands.
"""

from __future__ import annotations

from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.postgresql.copy_load import PostgreSQLCopyLoad
from opus_import.importdb.super import CarriedOver


class PostgreSQLSessions(PostgreSQLCopyLoad):
    """Sessions and carts carried from another schema of the database."""

    def carry_over_sessions(self, source_schema: str) -> CarriedOver:
        """Replace this schema's sessions and cart rows with another schema's.

        One transaction, committed at the end and rolled back on any failure, so a
        failure leaves this schema's two tables as they were: the source's
        ``django_session`` is read and its ``cart`` counted, so a source without them, or
        a schema the database lacks, fails before anything is written; then ``cart`` and
        ``django_session`` are emptied with ``DELETE`` and filled by two ``INSERT ...
        SELECT`` statements. Only the sessions that own a cart row in the source are
        copied, and only while unexpired, judged against the statement's time. A cart row
        is joined to this schema's ``obs_general`` by ``opus_id`` and to the sessions just
        copied by its session, and is written with this schema's own values of both. Only
        the columns every release's ``cart`` has are named.

        Parameters:
            source_schema: The schema to copy from, in this connection's database.

        Returns:
            The sessions and cart rows copied, and the cart rows the source held.

        Raises:
            ImportDBError: Before any statement, if the source's name is not a safe
                identifier, if it names this schema, whose emptying would empty the
                source, or if the connection is read-only, so that nothing could be
                copied; or if the server rejects a statement, for instance because the
                source lacks one of the tables. Each is logged.
        """
        with self._operation('carry_over_sessions'):
            try:
                source = self._quote_schema(source_schema)
            except ImportDBError as e:
                self._log_failure(
                    f'Failed to carry sessions and carts over from {source_schema!r}: {e}'
                )
                raise
            refusal = None
            if source_schema == self.db_schema:
                refusal = f'{source} is the schema it would write into'
            elif self.read_only:
                refusal = 'the connection is read-only, so nothing would be copied'
            if refusal is not None:
                message = f'Failed to carry sessions and carts over from {source}: {refusal}'
                self._log_failure(message)
                raise ImportDBError(message)
            # The source is validated by _quote_schema; the statements carry no values.
            reads = (
                f'SELECT 1 FROM {source}."django_session" LIMIT 1',  # nosec B608
                f'SELECT count(*) FROM {source}."cart"',  # nosec B608
            )
            writes = (
                'DELETE FROM "cart"',
                'DELETE FROM "django_session"',
                'INSERT INTO "django_session" ("session_key", "session_data", "expire_date") '  # nosec B608
                f'SELECT "session_key", "session_data", "expire_date" FROM {source}."django_session" '
                'WHERE "expire_date" > statement_timestamp() '
                f'AND "session_key" COLLATE "C" IN (SELECT "session_id" COLLATE "C" FROM {source}."cart")',
                'INSERT INTO "cart" ("session_id", "obs_general_id", "opus_id", "recycled") '  # nosec B608
                'SELECT "s"."session_key", "n"."id", "n"."opus_id", "c"."recycled" '
                f'FROM {source}."cart" AS "c" '
                'JOIN "obs_general" AS "n" '
                'ON upper("n"."opus_id") COLLATE "C" = upper("c"."opus_id") COLLATE "C" '
                'JOIN "django_session" AS "s" '
                'ON "s"."session_key" COLLATE "C" = "c"."session_id" COLLATE "C"',
            )
            with (
                self._statements(
                    f'Failed to carry sessions and carts over from {source}', rollback=True
                ),
                self.conn.cursor() as cur,
            ):
                for cmd in reads:
                    self._execute(cmd, cur=cur)
                    rows = cur.fetchall()
                source_cart_rows = rows[0][0]
                counts = []
                for cmd in writes:
                    self._execute(cmd, cur=cur, mutates=True)
                    counts.append(cur.rowcount)
        return CarriedOver(
            sessions=int(counts[2]),
            cart_rows=int(counts[3]),
            source_cart_rows=int(source_cart_rows),
        )
