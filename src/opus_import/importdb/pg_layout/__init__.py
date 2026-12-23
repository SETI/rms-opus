"""OPUS's PostgreSQL table layout: one set of rules, over a description no brand owns.

What a PostgreSQL OPUS table looks like -- each column's type, collation, default and
identity, the generated names of its indexes, constraints, sequences and enum types, the
``upper()`` twins of the indexes on its case-folded text, its foreign keys, and the
``obs_general`` view -- is decided here once, from a neutral description of a table
(`opus_import.importdb.pg_layout.model`). Two adapters build that description: one from
the import's table schemas (`opus_import.importdb.pg_layout.schema_files`), before any
row exists, and one in the benchmark harness from a MySQL catalog, for its copy of a
MySQL import. Both then take the same layout (`opus_import.importdb.pg_layout.layout`)
and the same statements (`opus_import.importdb.pg_layout.statements`).

The modules:

- `opus_import.importdb.pg_layout.model`: the neutral description of tables and views.
- `opus_import.importdb.pg_layout.names`: identifier quoting and every generated name.
- `opus_import.importdb.pg_layout.column_types`: the column classes, the collations, the
  type map and the defaults.
- `opus_import.importdb.pg_layout.layout`: the layout a description gives.
- `opus_import.importdb.pg_layout.statements`: the statements that create it.
- `opus_import.importdb.pg_layout.schema_files`: the description of a packaged table
  schema.
"""
