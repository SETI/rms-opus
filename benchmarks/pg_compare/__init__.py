"""Compare two PostgreSQL schemas: their structure, object by object, and their rows.

``python -m benchmarks.pg_compare DATABASE:SCHEMA DATABASE:SCHEMA`` reads each schema of
the harness-owned PostgreSQL server (``--server-file`` names another, as for
`benchmarks.pg_server`) and prints every difference between them, exiting 1 if there is
one, 0 if there is none, and 2 if the comparison could not be made. The two schemas may
be in one database or in two databases of the server: nothing is read across them, each
being read on a connection of its own and reduced on the server to the figures compared
here (`benchmarks.pg_compare._read`). The command holds the server's harness lock while it
reads, so no load or import of the harness changes either schema meanwhile; it starts no
server and changes nothing in either schema.

What it compares (`benchmarks.pg_compare._diff`):

- the tables and views, by name;
- each relation's columns in order, each with its type, collation, nullability, default,
  identity and the name of the identity's sequence;
- each table's indexes by name -- the primary key's, the unique ones, the ``upper()``
  twins -- each by its definition, uniqueness and validity;
- each table's constraints by name, a foreign key's actions and validation among them;
- each view's definition and options;
- the enum types and their labels in order, the collations the schema defines, and its
  sequences;
- each table's rows: their count, a digest of the rows that does not depend on their
  order, and per column its NULL count and a digest of its values, each value rendered
  by its type's rule (`benchmarks.pg_compare._data`), computed in the server.

What a copied MySQL import and a direct PostgreSQL import are expected to differ in is
left out, or compared by a rule of its own, by the classes `benchmarks.pg_compare._rules`
states, each with its reason; the report lists what each class did. ``--report FILE``
writes the snapshots, the differences and the classes as JSON.
"""

from benchmarks.pg_compare._cli import main
from benchmarks.pg_compare._diff import Comparison, Difference, compare_snapshots
from benchmarks.pg_compare._read import read_snapshot

__all__ = ['Comparison', 'Difference', 'compare_snapshots', 'main', 'read_snapshot']
