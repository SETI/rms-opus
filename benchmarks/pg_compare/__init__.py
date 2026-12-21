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

- the schema's owner and privileges;
- the tables (plain and partitioned), views and sequences, by name, each with its owner
  and privileges;
- each table's persistence, storage parameters (its TOAST table's among them), access
  method, tablespace, replica identity, row security and its forcing, the type it is of,
  the tables it inherits from, its partition key and its partition bound;
- each relation's columns in order, each with its type, collation, nullability, default
  (a generated column's expression and ``STORED`` or ``VIRTUAL``), identity and the name
  of the identity's sequence, statistics target, storage, compression, options,
  privileges, and whether it is the table's own and from how many parents it comes;
- each table's indexes by name, each by its definition, uniqueness, validity,
  tablespace, clustering, use as the replica identity and per-column statistics targets;
- each table's constraints by name, each by its definition, validation, deferral,
  ``NO INHERIT``, inheritance and enforcement; its NOT NULL constraints by column
  (`benchmarks.pg_compare._rules`);
- each table's triggers with their enabled state, rules, row security policies and
  extended statistics objects, and each view's triggers and rules;
- each view's definition and options;
- the enum types and their labels in order, the collations the schema defines, and each
  sequence's type, start, increment, bounds, cycling, cache, persistence, owning column
  and next value;
- the comment and security label on the schema and on every object in it, the schema's
  own comment left out where it is a copy's completion record (``copy_record``);
- every other object of the schema, or of something in it, by its kind and identity:
  other types, domains with their constraints, functions, procedures, aggregates,
  operators and their classes and families, conversions, text-search objects,
  extensions, materialized views, foreign tables, casts and transforms of its types,
  default privileges in it, and the publications that publish it, its tables, or every
  table or sequence; each with its definition and, where the catalog keeps them, its
  owner and privileges (`benchmarks.pg_compare._objects`), so that one on one side alone
  is a difference;
- each table's rows: their count, a digest of the rows that does not depend on their
  order, and per column its NULL count and a digest of its values, each value rendered
  by its type's rule (`benchmarks.pg_compare._data`), computed in the server.

It does not compare what the server gathers or derives rather than what the schema is
made of: planner statistics, dependency records, a relation's size and physical
counters, and the ``pg_attver`` attribute option the server stamps on each column. Nor
does it compare objects of the database or the cluster that are not in the schema --
roles, other schemas, languages, access methods, foreign servers, subscriptions, event
triggers -- or a publication's own settings beyond those named above.

What a copied MySQL import and a direct PostgreSQL import are expected to differ in is
left out, or compared by a rule of its own, by the classes `benchmarks.pg_compare._rules`
states, each with its reason; the report lists what each class did. ``--report FILE``
writes the snapshots, the differences and the classes as JSON.
"""

from benchmarks.pg_compare._cli import main
from benchmarks.pg_compare._diff import Comparison, Difference, compare_snapshots
from benchmarks.pg_compare._read import read_snapshot

__all__ = ['Comparison', 'Difference', 'compare_snapshots', 'main', 'read_snapshot']
