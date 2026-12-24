"""The PostgreSQL brand of the import pipeline's database interface.

`ImportDBPostgreSQL` is what `opus_import.importdb.get_db` returns for the
``PostgreSQL`` brand. Its OPUS tables live in one schema of one database, as the web
application reads them: the connection opens the configuration's ``database`` and puts
its ``schema`` alone on the ``search_path``.

The brand is a chain of layers, each a module of its own and each the base class of the
next, as the brand-independent layers are:

- `opus_import.importdb.postgresql.connection`: connecting with psycopg, the session,
  quoting, the statement runner's driver hooks, the SQLSTATEs, and the idle timeout.
- `opus_import.importdb.postgresql.catalog`: the table names and a table's columns, read
  from the server's catalog.
- `opus_import.importdb.postgresql.locks`: named locks as session advisory locks.
- `opus_import.importdb.postgresql.ddl`: creating, dropping, renaming, analyzing and
  settling a table, and the ``obs_general`` view, as the PostgreSQL layout gives them.
- `opus_import.importdb.postgresql.keys`: reading and building a table's keys and foreign
  keys, and setting an identity's next id.
- `opus_import.importdb.postgresql.writes`: inserting, upserting, updating, counting and
  deleting rows, and pointing the cart at a generation, each with the row counts, and the
  effect on a key a stored row holds, that both brands give.
- `opus_import.importdb.postgresql.reads`: a caller's queries, whole or streamed, a
  column's largest value, the comparison of a ``mult_list`` column with its junction
  table, and row locks.
- `opus_import.importdb.postgresql.copy_load`: the bulk load by ``COPY ... FROM STDIN``,
  and the foreign key checks PostgreSQL keeps.
- `opus_import.importdb.postgresql.sessions`: the web application's sessions and carts
  carried over from another schema.
- `opus_import.importdb.postgresql.queries`: the form of each part of a step's own query
  that differs by brand.
"""

from __future__ import annotations

from opus_import.importdb.postgresql.queries import PostgreSQLQueries

__all__ = ['ImportDBPostgreSQL']


class ImportDBPostgreSQL(PostgreSQLQueries):
    """The import pipeline's database interface, rendered as PostgreSQL.

    Its constructor is `opus_import.importdb.postgresql.connection.PostgreSQLConnection`'s,
    which connects.
    """
