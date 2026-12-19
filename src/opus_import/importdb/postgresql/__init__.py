"""The PostgreSQL brand of the import pipeline's database interface.

`ImportDBPostgreSQL` is what `opus_import.importdb.get_db` returns for the
``PostgreSQL`` brand. Its OPUS tables live in one schema of one database, as the web
application reads them: the connection opens the configuration's ``database`` and puts
its ``schema`` alone on the ``search_path``.

The brand is a chain of layers, each a module of its own and each the base class of the
next, as the brand-independent layers are:

- `opus_import.importdb.postgresql.unwritten`: the members of the interface the brand
  does not implement, each raising `NotImplementedError` naming it.
- `opus_import.importdb.postgresql.connection`: connecting with psycopg, the session,
  quoting, the statement runner's driver hooks, the SQLSTATEs, and the idle timeout.
- `opus_import.importdb.postgresql.catalog`: the table names and a table's columns, read
  from the server's catalog.
- `opus_import.importdb.postgresql.locks`: named locks as session advisory locks.
"""

from __future__ import annotations

from opus_import.importdb.postgresql.locks import PostgreSQLLocks

__all__ = ['ImportDBPostgreSQL']


class ImportDBPostgreSQL(PostgreSQLLocks):
    """The import pipeline's database interface, rendered as PostgreSQL.

    Its constructor is `opus_import.importdb.postgresql.connection.PostgreSQLConnection`'s,
    which connects. A member the brand does not implement raises `NotImplementedError`
    (`opus_import.importdb.postgresql.unwritten`).
    """
