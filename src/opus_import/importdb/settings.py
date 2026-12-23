"""Where and as whom the import connects to a database server.

`ConnectionSettings` is the one object that carries those five values from
`opus_import.importdb.get_db` into a brand's constructor, and from an open connection to
the sibling connections it opens, so that no signature repeats them and a brand that
needs more to connect has one place to add it.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ConnectionSettings:
    """The identity of one connection: the server, the schema, and the account.

    Attributes:
        hostname: The database server's host name.
        name: The database name. MySQL has no such concept above the schema and ignores
            it; PostgreSQL connects to it.
        schema: The schema holding the OPUS tables: a MySQL database, or a schema of the
            PostgreSQL database.
        user: The user to connect as.
        password: That user's password. It is left out of the object's ``repr`` so that
            a log line or a traceback that shows the settings does not show it.
    """

    hostname: str
    name: str
    schema: str
    user: str
    password: str = field(repr=False)
