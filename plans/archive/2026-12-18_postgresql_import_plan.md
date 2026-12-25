# PostgreSQL port, stage 2: the import

Stage 1 put the web application on PostgreSQL as a second brand, loaded by copying a
MySQL import (`plans/archive/2026-12-17_postgresql_read_path_plan.md`; its gate report is
`critiques/archive/2026-12-18_postgresql_read_path_gate_report.md`). On 2026-12-18 rfrench read
that report and ruled:

- go on to the import;
- the oldest PostgreSQL supported is the one Ubuntu 24.04 installs, which is 16;
- serving from PostgreSQL is supported if it works.

This plan is the import: `opus_import` writing a PostgreSQL database directly, so that
a PostgreSQL OPUS no longer depends on a MySQL import and a copy.

## What done means

1. `opus_import` with `brand = "PostgreSQL"` imports the same holdings MySQL's import
   does and produces the application layout: the tables, columns, types, collations,
   keys, index definitions and view that `benchmarks.brand_copy load-postgresql
   --application-layout` produces from a MySQL import of those holdings, holding the
   same rows.
2. That equality is checked by a tool, at test scale and at complete scale, and the
   golden suite passes on the directly imported database.
3. `pytest import_tests` passes on MySQL 8.0 and on PostgreSQL 16 against the same
   goldens, and CI runs both.
4. On MySQL the import sends the statements it sends today. Internal code may move; the
   statement text may not. The proof is a capture of the statements a MySQL run of the
   import suite sends, taken before and after each step.
5. An import benchmark by brand, at test scale and at complete scale, is in a report
   for rfrench before anything is published.

## Rules carried over

- New code never changes how a search is computed, and never changes MySQL's SQL.
- Nothing needs PostgreSQL 17 or later: no `JSON_TABLE`, no `MAINTAIN` privilege, no
  pattern matching on a nondeterministic collation.
- No compatibility shims; modules under 1000 lines; comments and docstrings describe
  the code as it is; countable claims are measured or not made.
- Agents do not commit. The orchestrator reads each diff and commits. Nothing is pushed
  and no pull request is opened without rfrench's word.
- Timed and complete-scale runs need an idle machine and rfrench's word; the harness
  owns its servers and never touches the system MySQL.

## Facts the plan rests on

These came from a read-only survey of the tree at `b1909b0d` and were spot-checked
against the code. Each is a thing a step must handle, not a description of the
finished software.

- **The import's database layer** is `opus_import.importdb`: an abstract base
  (`super.py`), one implementation (`mysql.py`), and a stub (`postgresql.py`). The
  base's stubs raise `NotImplementedError`; a good part of `mysql.py` is orchestration
  and error handling that is not MySQL's.
- **The copy tool reads a live MySQL catalog**, not the import's schema files. Its
  rules (types, text classes, index expressions, defaults, the view) are pure
  functions over that catalog's description. The import decides a table's types before
  any row exists, from the schema files.
- **One copy rule depends on the data.** An unsigned integer column keeps its width
  only when the largest stored value fits the signed type (`_pg_types.integer_type`).
  At complete scale `obs_files.size` is the one column that does not fit.
- **The copy names indexes and foreign keys after MySQL's generated names**
  (first column, then `_2`, `_3`, ...; `<table>_ibfk_<n>`).
- **PostgreSQL renames neither indexes nor constraints with a table**, and index names
  are unique in a schema, so the swap of an auxiliary table through `__new` has to
  rename them too.
- **A changed-row count.** `conditional_update` returns MySQL's count of rows changed;
  a PostgreSQL driver's count is rows matched.
- **An identity column is not advanced by rows that carry their own id**, where
  MySQL's `AUTO_INCREMENT` is.
- **Values read back differ by driver**: `timestamptz` as an aware datetime, `jsonb`
  parsed, `real` in PostgreSQL's text. The application already reads `real` as MySQL
  shows it (`mysql_float`), in a module the import cannot depend on.
- **SQL outside the database layer** that needs a brand's form: a boolean summed as an
  integer, `IFNULL` over mixed types, `<=>`, `LIKE` on a column whose collation is
  nondeterministic, `GROUP BY opus_id` under a case-sensitive collation, the ceilings
  on mult ids and observation ids, the idle timeout of a year, and the cross-schema
  comparison in the session carry-over.
- **Foreign-key checks are switched off for a bundle import** on MySQL
  (`foreign_keys_unchecked`); PostgreSQL has no session switch.
- **The import suite** reaches its server through one module
  (`import_tests/tools/golden_io.py`) and creates a MySQL database per run; some tests
  read MySQL's catalog directly.
- **Configuration already means one PostgreSQL database with a schema per OPUS
  database**: the application connects to `[database] database` with its
  `search_path` set to the schema.

## Decisions

The orchestrator's, taken here. A step that finds one of them wrong stops and says so.

- **ID1 Integer types are static.** Same width, signed: `uint1`, `uint2`, `mult_idx`
  and the flags are `smallint`, `uint4` is `integer`, `uint8` is `bigint`. One named
  exception, `obs_files.size`, is `bigint`. The copy takes the same static rule in
  place of its data-dependent one, and both refuse a value that does not fit. On
  PostgreSQL the ceilings follow the types: mult ids to 32,767 and observation ids to
  2,147,483,647.
- **ID2 Names come from the columns.** An index is named from its table and its key's
  columns by one shared function, a foreign key likewise, and neither repeats MySQL's
  generated numbering. The copy adopts the same function, so the two layouts agree in
  names as well. The swap renames a table's indexes, constraints and identity sequence
  in the transaction that renames the table.
- **ID3 The ICU collation lives in each schema**, as the copy makes it. A statement
  that compares text across two schemas names its collation.
- **ID4 Django's tables are Django's.** On PostgreSQL `manage.py migrate` creates
  them; the equality check leaves them out, and the golden suite on the imported
  database is their test.
- **ID5 The text guard is in the write path.** Text bound for a `c_upper` or
  `icu_level1` column is checked in Python as it is written (ASCII; no trailing space
  for `c_upper`), and the import's validation runs the copy's count as well. No
  `CHECK` constraint, which would change the layout.
- **ID6 Foreign keys during a bundle import** stay checked on PostgreSQL, and the
  brand's `_set_foreign_key_checks` changes nothing on the server. I0 found that a
  child table's chunk can commit before its `obs_general_rows` parent's and that the
  failed-index discard's delete of `obs_general_rows` cascades into `cart`; the ruling
  on those facts is that on PostgreSQL the load writes a parent's waiting rows before
  any chunk of a table referencing it, learning that it must from the database object
  as a requirement (keys checked at each statement), never by asking which brand it is,
  with MySQL's order of statements unchanged; the discard already deletes children
  first; and the cascade into `cart` is accepted as a difference. If parent-first
  loading cannot be had without restructuring how rows wait, I7 stops on that point
  and reports the smallest restructuring and what it would change on MySQL.
- **ID7 The connection** is psycopg, not autocommit, with `search_path`, the UTC time
  zone and the timeouts given at connect; loaders registered on that connection alone
  give `real`, `jsonb` and `timestamptz` values the forms MySQL's driver gives.
  `mysql_float` moves to `opus_support` for both to use.
- **ID8 Lock waits.** The import sets `lock_timeout` to InnoDB's default wait so the
  retry path means the same, and lifts it around an advisory-lock wait. Named locks
  are session advisory locks keyed by 64 bits of the hash that names them today.
- **ID9 Write-ahead log during loads**: measured in step I10 before anything is
  chosen.
- **ID10 `[import] server_tmpdir` and `scratch_dir`** are unused on PostgreSQL and
  said to be.
- **ID11 Without the driver** the PostgreSQL brand raises; it does not simulate.
- **ID12 The two raw `constraint` entries** in the schema files are parsed strictly on
  PostgreSQL into unique indexes; the schema files do not change.
- **ID13 Identity restart values** are compared as at least one past the largest id.
- **ID14 `conditional_update`** counts changed rows on PostgreSQL by excluding rows
  whose values already equal the new ones.
- **ID15 The swap, the switch of a generation and recovery keep their sequence of
  steps.** PostgreSQL's transactional DDL could merge some; this port does not.
- **ID16 The cleanup the database layer was already owed** (issue 1581) is done first
  where a second implementation would otherwise repeat it: abstract methods declared
  as such, the dead code inside `importdb` removed, one statement-and-error helper,
  one connection-settings object. The rest of that issue is left to it.

## Steps

Each step leaves every existing test passing on MySQL and its statement capture
unchanged. "Opus" and "Sonnet" name the class of agent the step suits.

- **I0 PostgreSQL 16 and the open facts** (done). On Ubuntu 24.04's 16.16 the layout
  loads and verifies at test scale and the golden suite passes with the count 19.0
  gives (the gate report's "After the gate"). The five open facts are recorded on 16,
  each with the statement that shows it, in the execution notes ("I0"): the writes
  inside `foreign_keys_unchecked` and the cascade among them, which ID6's ruling
  settles; the range of `idle_session_timeout`; the text a `real` renders as; `jsonb`
  key order against MySQL's JSON for the preview images; and the names past 63 bytes,
  with none colliding under a swap's temporary table names.
- **I1 Cleanup inside `importdb` and the capture tool** (Sonnet, reviewed). Abstract
  methods, dead code, a packet-size constant, a frozen connection-settings object. A
  tool that captures and normalizes the statements a MySQL run of the import suite
  sends. Acceptance: captures before and after are equal; no stub raises
  `NotImplementedError`.
- **I2 One statement-and-error helper** (Opus). Execution, error translation through
  the brand, commit outside a transaction; a null logger. Acceptance: capture equal;
  the existing MySQL statement tests unedited.
- **I3 Orchestration moves to the base** (Opus). The schema walk hands a brand a
  neutral description of columns and keys; bulk-load chunking and guarding, packets,
  caches and the read-only simulation move up; the grouping of key statements becomes
  the brand's. `super.py` is split so that no module passes 1000 lines. Acceptance:
  capture equal, a read-only import included.
- **I4 One PostgreSQL layout, in `src`** (Opus, design-heavy). The type map, text
  classes, names, index expressions, defaults, enum type names and the view move from
  `benchmarks/brand_copy` into the import's package behind a neutral model, with an
  adapter from a MySQL catalog (the copy's) and one from the schema files (the
  import's). ID1 and ID2 take effect here. Acceptance: a test that the two adapters
  give one layout for the test-scale and complete-scale definitions; a fresh
  test-scale copy verifies clean and passes the golden suite.
- **I5 The brand: session, catalog, locks** (Opus). Connection and loaders (ID7),
  SQLSTATE mapping, advisory locks, catalog reads, `get_db`. Acceptance: unit tests
  that pin the PostgreSQL statements; the import suite's layer tests on PostgreSQL 16.
- **I6 The brand: DDL, keys, swaps, view** (Opus). Acceptance: unit tests; the swap
  and generation tests of the import suite on PostgreSQL 16.
- **I7 The brand: rows** (Opus). `COPY ... FROM STDIN` with the text guard, inserts
  and upserts, `conditional_update`, multi-table writes, the carry-over, junction
  checks without `JSON_TABLE`, streaming reads. Acceptance: unit tests; the bulk-load,
  carry-over and mult tests on PostgreSQL 16.
- **I8 The SQL outside `importdb`** (Sonnet, reviewed). Each site listed above goes
  through a method of the database object. Acceptance: capture equal.
- **I9 The import suite on both brands** (Sonnet runs, Opus for failures). A brand
  switch in the suite's database module, schema creation and removal, per-brand forms
  of the tests that read a catalog. Acceptance: the suite passes on MySQL 8.0 and on
  PostgreSQL 16 with the same goldens, coverage held.
- **I10 Equality and the benchmark** (Opus for the comparer, Sonnet for the runs). A
  comparer of two PostgreSQL schemas (columns, defaults, identity, indexes,
  constraints, view, enum labels, data digests). `bench_import --brand postgresql`
  and `compare --brands` over the import's metrics. Acceptance, at test scale and
  then complete scale: a MySQL import copied equals a PostgreSQL import; the golden
  suite passes on the direct import; a table of import times by brand.
- **Gate.** A report to rfrench with the equality result and the import times by
  brand. Complete-scale runs before it need their word and an idle machine.
- **I11 Operations, CI, guides** (Sonnet). The deploy chain's dump and load, the
  scripts, a PostgreSQL 16 job in CI for the import suite, the guides. Acceptance:
  the job green; Sphinx with warnings as errors.
- **I12 Review and publication.** Two independent reviews, then local CodeRabbit and
  astra reviews in batches of at most 100 files, then pull requests on rfrench's word.

## What could stop it

- PostgreSQL 16 lacks something the import's statements need. The application's did
  not.
- The layout the schema files give cannot equal the one the catalog gives without
  changing MySQL's DDL. Then the difference goes to rfrench as a list.
- A complete-scale import on PostgreSQL is slower than MySQL's by enough to matter.
  That is a result for the gate, not a reason to stop early.

## Execution notes

Facts a later step needs that the plan above does not hold. Each is as of the step that
wrote it.

### I0

- **Writes inside `foreign_keys_unchecked`.** The span covers `import_one_bundle` in
  `do_import_steps`' `--import` loop and in `_import_claimed_bundle`, and MySQL's
  `add_foreign_keys`. Inside a bundle's span a child table's chunk (`obs_files`, the
  junction tables) is loaded and committed as soon as its own queue reaches
  `transaction_rows` (`TableRowSink._wait`), so it can commit before the
  `obs_general_rows` rows it names: the MySQL capture of the import suite has 99 of 141
  bundle spans load a child before `obs_general_rows`, in the tests that set
  `transaction_rows` to 7. On PostgreSQL that child chunk fails its key (`insert or
  update on table "obs_files" violates foreign key constraint
  "obs_files__obs_general_id__fkey"`), deferred or not, since each chunk is its own
  transaction. The failed-index discard deletes children first and `obs_general_rows`
  last; `cart` references `obs_general_rows` `ON DELETE CASCADE`, so with keys checked
  the discard's delete cascades into `cart`. `session_replication_role = replica`, the
  nearest to `foreign_key_checks = 0`, needs a superuser. A fresh import has no foreign
  key on an observation table while it loads; an append to a finalized schema has them.
  Ruling (ID6): keys stay checked on PostgreSQL; parent before child on load, which the
  load learns from the database object as a requirement and never by asking the brand;
  MySQL's order unchanged; the cascade into `cart` accepted. I7 implements it.
- **`idle_session_timeout` and `idle_in_transaction_session_timeout`** are milliseconds,
  0 to 2,147,483,647 (`pg_settings`), 0 off; `SET idle_session_timeout = 31536000000`
  (a year) fails with "Value exceeds integer range". The brand sends 0 past the maximum
  (I5).
- **A `real`'s text.** With 16's `extra_float_digits` of 1, `col::text` differs from
  MySQL's `CAST(col AS CHAR)` for 63 of the 158 distinct values of each of
  `obs_wavelength.wavelength1` and `wavelength2` at test scale, always by more digits;
  `mysql_float` of PostgreSQL's text equals MySQL's driver value for all 29,752 rows of
  both columns and for every made-up binary32 value tried, extremes and `-0.0` included.
- **`jsonb` key order.** `jsonb` and MySQL's JSON both order an object's keys shorter
  first, then bytewise; `obs_preview.preview_images` (29,752 of 29,752 rows) and
  `param_info.ranges` (7 of 7) read back byte for byte equal at test scale. Numbers
  would differ (`1e2`, `1.50`), and neither column holds such a number.
- **Names past 63 bytes.** Of the 267 names the layout gives the packaged schemas, 54
  are cut, all plain indexes, on `obs_ring_geometry` and `obs_surface_geometry_target`.
  Under `<table>__new`, `__old` and `__prev` (`table_swap.py`) no two objects share a
  name in the relation namespace, the type namespace or a table's constraints, and no
  object keeps under `__new` the name it has under the final one. The
  `obs_surface_geometry__<target>` names were not in that check; I6's tests add one.

### I1

- The capture tool is `import_tests/tools/sql_capture`: a pytest plugin that records, and
  `compare`, which exits 1 on a difference. `docs/dev_guide_testing.rst` says how to run
  both. It hooks `MySQLdb`'s connection class, in the suite's process and in every
  process the suite starts, so the pipeline's, Django's and the suite's own statements
  are all in it.
- Two captures of one tree do not hold the same statements: the tests that start racing
  importers, kill them or poll send a different number each run. The comparer therefore
  compares those tests (`TIMING_DEPENDENT_TESTS`) by the set of distinct statement texts
  alone, and there a statement only one side sent is a difference only when the other
  side also sent one of its own. A statement added to or dropped from those tests alone
  can pass unseen; a changed text cannot. Every other test is compared statement by
  statement within each connection.
- A lock's name holds a digest of the schema's name, which differs by run, so lock names
  are compared by their order of first use on a connection and not by text. A step that
  changes how a lock is named must check that by a unit test.
- `importdb/postgresql.py`, the stub the facts above mention, is gone, and the base
  class's methods are abstract: a brand that lacks one cannot be instantiated.
- A brand's constructor takes one frozen `ConnectionSettings`
  (`importdb/settings.py`); `get_db`'s signature is unchanged.
- `super.py` and `mysql.py` are both over the 1000-line limit, as they were before; I3
  splits the first.

### I2

- Every statement goes through `importdb/statements.py`'s `StatementRunner`, the base of
  `ImportDBSuper`: `_run` for one statement, `_statements` for a unit a site reads a
  cursor in. A brand supplies `_run_statement` and `_translate_error` and nothing else of
  the control flow. I3 leaves the module where it is: it is already out of `super.py`.
- The arguments are the deliberate differences: `failure=None` where the caller reads
  the error (`USE`, the lock-waiting `RENAME`, the tolerated `local_infile` and
  `sql_log_bin`); `commit=False` for `wait_timeout`; `rollback=True` for the cart
  repoint, the session carry-over and a bulk load.
- `stream_select` and `carry_over_sessions` commit only outside a transaction now, as
  every other unit does; neither is ever called inside one, and the capture is equal.
- A connection given no logger has `NULL_LOGGER`. The one test of a logger left is
  `_has_logger()` in `_enter`, which keeps a logger-less sibling from swapping
  `warnings.showwarning`.
- The import suite's server never sends `SET GLOBAL local_infile`, `SET sql_log_bin` or
  `SET SESSION innodb_tmpdir`, and refuses a schema only as absent; those sites are
  pinned by `tests/opus_import/test_importdb_mysql_statements.py` instead of the
  capture.

### I3

- The interface is a chain of modules, each class the base of the next, each using only
  those below it: `statements.StatementRunner` → `connection.ImportDBConnection`
  (settings, transaction, warnings, the shared state) → `catalog.ImportDBCatalog`
  (names and columns caches, `create_table` / `drop_table` / renames / `analyze`) →
  `rows.ImportDBRows` (packets, updates, the counter, the cart repoint) →
  `bulk_load.ImportDBBulkLoad` (chunks, guard, fall back to packets) →
  `index_build.ImportDBIndexBuild` (`build_indexes`) → `super.ImportDBSuper` (retry,
  `named_lock`, the operations a brand writes whole) → `mysql.ImportDBMySQL`. The
  exceptions are in `errors.py`. `python -c "from opus_import.importdb.super import
  ImportDBSuper; print(*sorted(ImportDBSuper.__abstractmethods__), sep='\n')"` lists
  what a brand implements. The boundaries follow what PostgreSQL adds to each: I5 adds
  to the connection and catalog hooks, I6 to the catalog and index build, I7 to rows
  and the bulk load, so no step has to move a method between modules again.
- The chain is linear on purpose, one class per module, each the base of the next:
  each layer uses only those below it, and a brand subclasses the last, so it inherits
  every layer through one base and every hook it implements is one the chain declares.
- The neutral model is `definition.py`: `table_definition(name, schema)` builds a
  frozen `TableDefinition` (name; `entries`, each a `ColumnDefinition` or a
  `UniqueConstraint`, in schema order; `keys`, the declared `TableKey`s). A column has
  `name`, `field_type` (the schema's name for it), `not_null`, `default` (None for
  absent, null and `"NULL"`; `''` kept), `auto_increment`, `charset`, `enum_values`
  and `form_type` (`param_info`'s). A constraint entry must read exactly
  `CONSTRAINT <name> UNIQUE (<col>,...)`. The catalog chooses the keys (keep set or
  declared) and hands both to `_create_table_statement(definition, keys, *,
  if_not_exists)`.
- MySQL's `CREATE TABLE` rendered from the model equals the old render from the raw
  schema for every packaged schema, both ways of `if_not_exists`:
  `tests/opus_import/test_importdb_definition.py`.
- Read-only answers are the base's: `_simulates_writes()` (MySQL adds "no driver"),
  `[SIM]` logs, no cache change for a table not created, `update_row` 0,
  `conditional_update` -1, `repoint_cart` (0, 0), `named_lock` takes nothing. A
  read-only reimport and finalization run in the import suite
  (`import_tests/test_read_only.py`) and change nothing.
- The bulk load's refusal is `bulk_load.BulkLoadRefusedError`, raised by a brand's
  `_load_chunk`; `bulk_load_path` is the base's attribute, `BULK_LOAD_PATH_INSERT`
  by default; `BULK_LOAD_PATH_FILE` is MySQL's.
- The grouping of key statements is the brand's: `add_keys_statements(table_name,
  schema, keys, space_budget) -> list[IndexStatement]` on `ImportDBIndexBuild`. The
  step (`steps/do_indexes.py`) keeps which tables, which keys are missing, the
  ANALYZE first, the foreign keys, the pool, the order and the logging. MySQL's is the
  grouping the step had (each key's estimate read in order, keys taken in order into
  one `ALTER TABLE` until the next would pass the budget); `key_space_bytes` and
  `add_keys_statement` are MySQL's own now, not abstract. Every brand labels a
  statement with `index_build.key_label`, so timings name keys alike across brands.
  The hook takes the raw schema, for the estimate. PostgreSQL's is free to give one
  statement a key. `tests/opus_import/test_importdb_key_statements.py` pins MySQL's
  statements, labels, estimates and row-count queries against the step's former
  grouping for every packaged schema under four budgets.
- The capture records the run's pytest base temporary directory (`run.json` in the
  capture directory, every spelling: resolved and as `--basetemp` gave it) and the
  comparer replaces it wherever it appears, counted as "base temporary directory, as
  the run recorded it". Two captures under different `--basetemp` compare equal as they
  are. A capture taken before this has no record, and only pytest's default
  directories are replaced in it, by shape.
- `mysql.py` is over 1000 lines still. The type tables with `_column_clause` and
  `_read_columns`, and the row statements, are the parts that would split off whole.

### I4

- The layout is `src/opus_import/importdb/pg_layout/`. Input is the neutral model
  (`model.py`): `Table(name, columns, primary_key, keys, foreign_keys)`, `Column(name,
  kind, not_null, width, length, digits, fraction_digits, enum_values, default,
  identity, ascii_only, search_role)` with `kind` a `ValueKind` (integer, real,
  decimal, text, enum, binary, datetime, date, json) and `width` an integer's or a
  real's declared bytes, `Key(unique, parts)` of `KeyPart(column, prefix, descending)`,
  `ForeignKey(columns, referenced_table, referenced_columns, on_update, on_delete)`,
  `View(name, table, columns, security_invoker)`. Output is `layout.SchemaLayout` of
  `TableLayout`s (columns with type, collation, class, default literal, identity
  sequence; `primary_key_name`; `indexes` in the description's key order; `upper_twins`,
  each with `twin_of`; named foreign keys) and `ViewLayout`s. `statements.py` renders a
  `TableLayout`; it holds no rule of its own.
- Where each rule lives: names in `names.py` (`pg_name`, the part builders, quoting);
  types, classes, collations, defaults and `search_role` in `column_types.py`; indexes,
  twins, the mult id type and the refusal of two objects of one name in `layout.py`;
  statements in `statements.py`; the schema-file adapter in `schema_files.py`. The
  copy's adapter is `benchmarks/brand_copy/_pg_layout.py` (`described_table`,
  `described_view`, `copy_layout`, `index_labels`); what stays in the harness is the
  copy's alone: row streaming and the stored-text count, the refusal of a stored value
  past its type (`integer_problems`, and `ApplicationLayout.mult_id_types` for mult
  text), the identity restart value (`restart_value`), index-build memory, timings,
  settling, verify, and the load's own collation option (`TextCollation`, a subclass of
  `column_types.Collation` that refuses with `CopyError`).
- What each adapter supplies. The schema files give kind and size from `field_type`,
  `ascii_only` from `field_charset`, the search role from `pi_form_type`, no default for
  `""`, and keys as the import leaves them on MySQL: declared keys, each `constraint`
  entry as a unique key, and a plain key on a foreign key's columns where no key leads
  with them (MySQL makes that index for `cart.obs_general_id` and
  `definitions.context`). The catalog gives kind and size from the MySQL type
  (`float` a 4-byte real, `double` 8), `ascii_only` from the character set, the search
  role from the dump's `param_info` rows, each key part spelled as the table spells the
  column, and the view by parsing MySQL's `SELECT` text.
- Facts only one side holds, and how the layout gets each: the referential actions and
  the view's `SECURITY INVOKER` are not in the schema files, so `schema_files.py`
  states what `mysql.py` renders (`ON UPDATE CASCADE`, `ON DELETE` from the schema;
  invoker); `obs_general` versus `obs_general_rows` and the view's columns are only the
  import's (`generations`), and the catalog only has the physical table and MySQL's
  text; integer maxima, `AUTO_INCREMENT` counters, row counts, MySQL collations and
  MySQL key names are only the catalog's, and none of them enters the layout -- they
  feed the copy's refusals, restarts, ICU source check and labels; Django's tables are
  only the catalog's and are left out of the equality (ID4).
- ID1 as built: `INTEGER_TYPE_BY_WIDTH` (1, 2 `smallint`; 3, 4 `integer`; 8 `bigint`)
  and `WIDENED_INTEGER_COLUMNS` (`obs_files.size` `bigint`). On the dumps this changes
  one column's type, `obs_files.size`, at test scale (`integer` before); at complete
  scale it was already `bigint` by its values. The copy no longer widens anything
  (`numeric(20,0)` is gone): it refuses, before reaching a server, an integer value or
  identity restart past its type, and a mult text value past `mult.id`'s type, whose
  type is now `mult.id`'s declared width's (`smallint`).
- ID2 as built: `<t>__pkey`, `<t>__<cols>__key`, `<t>__<cols>__idx`, the twin `<index
  name parts>__upper`, `<t>__<cols>__fkey`, the identity sequence `<t>__<col>__seq`
  (named in `GENERATED BY DEFAULT AS IDENTITY (SEQUENCE NAME ...)`, so the swap can
  rename it), the enum type `<t>__<col>` as before. A name past 63 bytes is cut and
  given `_` and eight hex digits of SHA-256 of the whole. A step that adds a suffix
  such as `__new` should build it from the parts through `pg_name`, not append to a
  built name. The copy's timings, `upper_twins` record and `sizes` labels still name
  MySQL's keys (`index_labels`), so results before and after compare.
- Proofs: `tests/benchmarks/test_brand_copy_pg_layout.py` (three tables, catalog
  against schema files); the same comparison over the test-scale and complete-scale
  dumps' definitions found no disagreement in any non-Django table or the view. The
  DDL the copy sends, rendered before and after over both dumps, is the same statement
  for statement once names are mapped back and the sequence clause removed, but for
  `obs_files.size` at test scale.
- Index order within a table is the description's, so the copy builds in the order it
  did; layouts are compared with indexes as sets.

### I5

- The brand is the package `src/opus_import/importdb/postgresql/`, a chain of layers:
  `unwritten.py` (`PostgreSQLUnwritten`, directly on `ImportDBSuper`), `connection.py`,
  `catalog.py`, `locks.py`, and `ImportDBPostgreSQL` in `__init__.py`. Every abstract
  member no layer implements has a body in `unwritten.py` that raises
  `NotImplementedError('The PostgreSQL brand does not implement <name>')`; the guide
  gives the command that lists them. I6 and I7 add their own layer modules between
  `unwritten.py` and `connection.py` -- or above `locks.py` -- and delete each stub they
  replace; a unit test fails while a layer and the stub both define one member, and
  another while `unwritten.py` holds anything but stubs. When it is empty, delete it and
  derive `PostgreSQLConnection` from `ImportDBSuper`.
- `get_db` opens the brand for `PostgreSQL`, so `opus_import` against PostgreSQL now
  connects, creates the schema, and fails at its first unwritten operation; the user
  guide, the template and `DATABASE_BRANDS`' comment say so. I9's `NotImplementedError`
  count reaching zero is the end of that.
- Session (ID7) is all in the connect call's `options` (`opus_support.libpq_options`):
  `search_path` the quoted schema alone, `TimeZone=UTC`,
  `default_transaction_isolation=read committed`, `lock_timeout=50000`;
  `client_encoding=UTF8`, `application_name=opus_import`. Not autocommit. A server
  below 16 is refused. The schema is created with `CREATE SCHEMA` if `pg_namespace`
  lacks it; the database never is.
- **`lock_timeout` 50 s bounds every lock wait, DDL's included.** MySQL's DDL waits on
  `lock_wait_timeout` (a year by default) and `_execute_waiting_for_locks` bounds only
  the swap's `RENAME`. I6 must decide, per DDL site, whether to lift it
  (`set_config('lock_timeout', ..., true)` inside the unit, as `_wait_for_named_lock`
  does) or let 55P03 end the wait; `_execute_waiting_for_locks` reads 55P03 as the
  timeout.
- Failure handling: `_run_statement` rolls back a failed statement outside a
  transaction (PostgreSQL would refuse every later one); inside one, the failure aborts
  the whole transaction. Today no caller goes on inside a transaction after a failure:
  `retrying` rolls back before the mult insert reads its duplicate key back. **Code that
  catches a failure inside a transaction and goes on needs a savepoint** on PostgreSQL.
  One edge: `named_lock`'s release after a failed body would itself fail inside an
  aborted transaction and is suppressed, leaving the lock held until the session ends;
  no caller takes a named lock inside a transaction.
- SQLSTATEs: retryable 40P01, 40001, 55P03; duplicate 23505. MySQL 1049 has no
  counterpart (the schema is found in the catalog), nor 1148/2068/3948 (no file load).
  The constants are repeated from `opus_app/apps/tools/sql_dialect/base.py`; no shared
  home was made for four strings.
- Loaders on the connection alone: `float4` -> `mysql_float` (moved to
  `opus_support.postgresql`, which the web app's dialect now imports), `json` and
  `jsonb` -> text, `timestamptz` -> naive UTC (a subclass of psycopg's
  `TimestamptzLoader`). Text format only; a binary-format cursor (`COPY ... TO` in
  binary, `cursor(binary=True)`) would bypass them.
- Catalog: names and `obs_general`'s kind from `information_schema.tables`; columns from
  `pg_attribute`/`pg_type`/`pg_attrdef` with `attnotnull` (unaffected by 18+'s named
  NOT NULL constraints). Types map back through `pg_layout.column_types`
  (`smallint` -> `int2`, `integer` -> `int4`, `bigint` -> `int8`, `real` -> `real4`,
  `double precision` -> `real8`, `character varying(N)` -> `varcharN`, `text`, `jsonb`
  -> `json`, `bytea` -> `binary32`, `timestamp...` -> `datetime`, enum -> `enum`); so
  `uint*`, flags and `mult_idx` read back signed and a mult text column as `int2`.
  **Any caller comparing `table_info` with a schema file's `field_type`** (the
  generation and schema-version checks) must compare through the layout, not by
  equality -- I6/I9's concern. Defaults: a cast literal as its text, `NULL` as None,
  else the expression as written. No `field_charset`.
- Named locks: key = first 16 hex digits of the `lock_name` digest as signed int64
  (`advisory_lock_key`); session advisory locks; `pg_locks` read with
  `((classid::bigint << 32) | objid::bigint)`, `objsubid = 1`, this database. Holder id
  is a backend pid (`pg_terminate_backend`), not a MySQL connection id (`KILL`):
  I9's `test_coordinator`/`test_concurrent_import` send `GET_LOCK`, `IS_USED_LOCK` and
  `KILL` directly and need per-brand forms. Locks are per database, not per server.
- `set_idle_timeout` sets `idle_session_timeout` and
  `idle_in_transaction_session_timeout`, committed (a held-open transaction would be
  idle in transaction); past 2,147,483 s it sets 0, no limit, so
  `LOCK_CONNECTION_IDLE_SECONDS` (a year) is no limit on PostgreSQL.
- `_set_foreign_key_checks` is left to I7: ID6 waits on I0's facts, which are not
  recorded in this plan. Nor are I0's other open facts (idle-timeout range, `real`
  text, `jsonb` key order against MySQL's JSON for preview images, 63-byte names with
  `__new`/`__upper`); I5's live tests pin the first and that one JSON object reads the
  same on both brands, not the preview images'.
- ID10: `scratch_dir` is accepted and unused by the constructor; `server_tmpdir` is
  for I6's index build.
- The ICU collation `case_accent_insensitive` is not created by I5: I6 creates it with
  the schema's first table.
- Live tests: `import_tests/test_session_layer.py`, on the brand
  `OPUS_TEST_DB_BRAND`/`[database] brand` names (with `OPUS_TEST_DB_DATABASE`);
  `DatabaseCredentials` carries `brand` and `database`. Every other suite module
  connects to MySQL regardless; I9 makes them read the brand.

### I6

- Two layers above `locks.py`: `ddl.py` (`PostgreSQLDDL`: create, drop, rename,
  `_execute_waiting_for_locks`, analyze, the view) and `keys.py` (`PostgreSQLKeys`:
  `read_table_keys`, `add_keys_statements`, `add_foreign_key_statement`,
  `add_foreign_keys`, `index_space_budget`, `_prepare_index_session`,
  `_size_index_sort`, `set_next_id`); `ImportDBPostgreSQL` derives from `PostgreSQLKeys`.
  `unwritten.py` keeps the rows, counters, cart, bulk load, `_set_foreign_key_checks`
  and the operations a brand writes whole (the guide's command lists them).
- **Every object comes from `pg_layout`.** `schema_files.described_table_layout`
  lays one table out in the application layout, a mult text column typed from the
  packaged `mult.json` (`packaged_mult_id_type`; `TABLE_SCHEMA_DIR` moved to
  `importdb/definition.py`, which `import_util` re-exports by import);
  `key_indexes`/`key_foreign_key`/`created_layout` map `table_keys.TableKey` values
  to the layout's indexes, twins and foreign keys. Added to `pg_layout`:
  `layout.foreign_key_layout`, `renamed_objects`/`RenamedObject`/`RenamedKind`;
  `statements.foreign_key_clause`, `foreign_key_statement`, `identity_restart_statement`,
  `rename_statement`, `view_statement(replace=, condition=)`;
  `Collation.create_statement(if_not_exists=)`. The copy's DDL is unchanged (rendered
  before and after for the test- and complete-scale dumps: identical). A unit test
  requires that every packaged table, created and keyed through the brand, gets
  exactly the layout's statements; a live test compares the whole catalog with the
  layout's own statements run in a schema beside it.
- **Create** is one transaction: `SET LOCAL lock_timeout = 0`, a
  `pg_advisory_xact_lock` on `lock_name(schema, 'create_table')` serializing creations
  in the schema, `CREATE COLLATION IF NOT EXISTS` for the ICU collation when the table
  has application text (so the first such table creates it), then the layout's enum
  types, table, indexes and twins and one validated `ALTER TABLE` of the foreign keys;
  `if_not_exists` wraps the table's statements in a `DO` block guarded by
  `to_regclass`. Drop also drops the table's enum types (read from the catalog).
- **Rename (ID2)** takes each table's schema: `rename_tables_atomically(renames, *,
  schemas, ...)` and the hook `_rename_tables_statement(renames, schemas)` (MySQL
  ignores it; its capture is unchanged). Each table is laid out under its old and new
  names and every object the layout names from the table (primary key, indexes, twins,
  foreign keys out, identity sequence, enum types) is renamed, right after the table,
  in one transaction. Every object of the layout must exist, so a key-filtered table
  cannot be renamed before finalization keys it (no caller does). Foreign keys into a
  table follow it by identity, as on MySQL. PostgreSQL 18+'s `<table>_<column>_not_null`
  constraints keep the name of the table they were created under; nothing names them
  and their names are per table, so they are left (not run on 19, which was stopped).
- **Lock waits (ID8):** every create, drop, drop of the view, unbounded view, analyze,
  index build, foreign key and identity restart lifts `lock_timeout` for its own
  transaction and restores the session's (`SET LOCAL lock_timeout TO DEFAULT`), as
  MySQL's DDL waits `lock_wait_timeout`. The swap's rename and the bounded view set
  `SET LOCAL lock_timeout = <bound ms>` per attempt and retry on 55P03 and 40P01, the
  rename's failure logged as MySQL's is. No DDL runs inside a caller's transaction.
- **Keys:** one `IndexStatement` per key (its index and its twin, `key_label([key])`,
  no estimate); `read_table_keys` from `pg_index` (expression or partial indexes, the
  twins, are not keys) and `pg_constraint`; foreign keys added checked, one statement
  each, with no `foreign_keys_unchecked` around them (an orphan fails the add on
  PostgreSQL where MySQL's validation counts it). No memory or parallelism is set:
  `maintenance_work_mem` and `max_parallel_maintenance_workers` are the server's;
  `index_space_budget` is None, so `do_indexes` logs "no space budget" and an estimate
  of 0 bytes on PostgreSQL. `set_next_id` restarts the identity at
  `max(next_id, largest + 1)`.
- `obs_surface_geometry__<target>` is a category, not a table: the import never creates
  one. The tests lay one out from `read_schema_for_table` (the target template under the
  body's name) and create, key and rename it: its cut names stay distinct.
- For I7: the ruling's parent-first load and `_set_foreign_key_checks` as a no-op are
  still unwritten. For I8/I9: the swap and generation tests of the import suite
  (`test_table_swap`, `test_generations`) need rows written (`insert_rows`, the bulk
  load) and `general_select`, so none runs on PostgreSQL yet; `import_tests/test_ddl_layer.py`
  is I6's live acceptance and, like `test_session_layer.py`, is run alone on
  PostgreSQL.

### I7

- Four layers above `keys.py`: `writes.py` (`PostgreSQLWrites`: inserts, upserts,
  keeping inserts, updates, counter, cart, deletes, `last_insert_id`), `reads.py`
  (`PostgreSQLReads`: `general_select`, `stream_select`, `find_column_max`,
  `list_junction_mismatches`, `lock_first_row`, `lock_row`), `copy_load.py`
  (`PostgreSQLCopyLoad`: `_load_chunk`, `_set_foreign_key_checks`, the bulk-load path)
  and `sessions.py` (`PostgreSQLSessions`: `carry_over_sessions`). `unwritten.py` is
  deleted; `PostgreSQLConnection` derives from `ImportDBSuper`, `ImportDBPostgreSQL` from
  `PostgreSQLSessions`, and a unit test requires no abstract member and no stub.
- **Values.** The connection registers one dumper: a `bool` goes as `smallint` 1/0 (in
  parameters and in COPY text), as MySQL's driver sends it. Everything else is
  psycopg's default; the capture's parameter types (str, None, int, naive datetime,
  numpy float64, bool, float, numpy str_, bytes) each round-trip in the live test.
- **Upserts.** `conflict_target(table)` lays out the packaged
  schema and returns its primary key, refusing a table with another unique key or no
  schema. The import upserts into `mult_group` alone (a unit test reads the calls):
  target `("field_id","grouping")`. Keeping inserts are a targetless `ON CONFLICT DO
  NOTHING`.
- **ID14.** `conditional_update` takes its statement from a new concrete base hook,
  `ImportDBRows._changed_rows_update` (MySQL keeps the default; capture equal). The
  PostgreSQL override appends `AND (<col> [COLLATE "C"] IS DISTINCT FROM <new>[cast])`
  for every assigned column: text by bytes, `real4` cast to `real`, `datetime` to
  `timestamp(0) with time zone`.
- **ID5.** `text_problem` (ASCII only for `c_upper` and `icu_level1`, no trailing space
  for `c_upper`) runs on every insert, upsert, keeping insert and COPY chunk before
  anything is sent; the classes come from the columns' collations. `COPY "t" (...) FROM
  STDIN` goes through `_run_statement`, which writes `CopyRows` with `copy.write_row`.
  `BulkLoadRefusedError` is unreachable on PostgreSQL; MySQL's warnings check becomes
  the server's own error plus a stored-row count check.
- **ID6.** `ImportDBConnection.keeps_foreign_keys_checked` (False; True on the brand)
  is read by `TableRowSink._load`, which first loads the waiting rows of the table's
  parents (`do_import_index._parents`, from each schema's foreign keys, junction
  schemas included). No restructuring was needed: an observation's rows are emitted
  parent first. MySQL's load order is unchanged (unit test, and capture equal).
- **Carry-over:** the source is a schema of the same database; one in another database
  is unreachable and fails the first read.
- **Catch-and-carry-on:** only `do_import_mult._add_value` expects a failure inside a
  transaction, and `retrying` rolls back before raising it; it works on PostgreSQL
  (live test). Every other catch is outside a transaction.
- `TABLE_SCHEMA_DIR` is no longer re-exported by `import_util`; every caller imports
  it from `opus_import.importdb.definition`.
- **Plan error:** the I7 acceptance names the bulk-load, carry-over and mult tests of
  the import suite on PostgreSQL 16. None can run there before I8/I9: their fixtures
  open `'MySQL'` by name (`test_bulk_load.bulk_db`, `test_mult`, `test_carry_over`),
  read through `golden_io` (MySQLdb only), and depend on `main_run`, a full import
  whose run file `build_run` writes with `brand = "MySQL"`. The live acceptance is
  `import_tests/test_rows_layer.py`, run alone on PostgreSQL as the other layer tests
  are, and on MySQL with the same expectations.
- For I8: statements sent from outside `importdb` (`general_select`/`stream_select`
  callers in `surface_geometry`, `validation_queries`, `do_duplicate_ids`,
  `do_finalize_mult`, `do_import_tables`, `do_generation_purge`, `do_validate`; the
  WHERE clauses given to `read_rows`, `update_row`, `conditional_update`,
  `delete_rows`, `lock_row` across the steps). MySQL-only text found: `SUM(<col> IS
  NULL)` and `IFNULL` in `validation_queries`. To check on PostgreSQL 16: `LIKE` against
  an `icu_level1` column (nondeterministic collation) in `do_validate`;
  `SUM`/`COUNT` result types (int, not Decimal); comparisons of text with the ICU
  collation where MySQL's was `ascii_bin` or `utf8mb4_bin`.
- For I9: the per-brand forms needed by the bulk-load, carry-over and mult tests are
  the three blockers above.

### I8

- **Sites.** Every statement a module outside `importdb` assembles goes to
  `general_select`, `stream_select`, or a WHERE clause of `read_rows`, `update_row`,
  `conditional_update`, `delete_rows`, `lock_row` or `lock_first_row`
  (`grep -rnE "general_select\(|stream_select\(|read_rows\(|update_row\(|conditional_update\(|delete_rows\(|lock_row\(|lock_first_row\(" src/opus_import --include=*.py | grep -v importdb/`).
  Every identifier was already quoted by `db.quote_identifier`. Most are the same on
  both: `col=%s`, `IS NULL`, `IN`, numeric ranges, `EXISTS`, `DISTINCT`, `MAX`,
  `ORDER BY` an integer, `LIMIT %s`, joins on integer ids, and `=` between text of one
  source (bundle ids from the holdings' paths, `category_name`, `slug`).
- **MySQL's, now methods of the database object** (`ImportDBSuper`, after
  `find_column_max`; MySQL's forms in `importdb/mysql_queries.py`, the base of
  `ImportDBMySQL`; PostgreSQL's in `importdb/postgresql/queries.py`, above
  `sessions`): `count_nulls` (`SUM(c IS NULL)`), `value_or_null_text(column,
  field_type)` (`IFNULL(c,'NULL')`), `null_safe_equal` (`<=>`), `like_ignoring_case`
  (`LIKE` on `param_info.category_name`), `folded_text` and `repeated_values_query`
  (`opus_id` grouped, joined and ordered, and the bundle-id comparison in
  `validate_pds_bundle_ids`), and `largest_integer` (the `mult.id` and
  `obs_general.id` ceilings, which were constants: `MAX_MULT_ID`, `PINNED_ABSENT_ID`
  and `bundle_registry.MAX_OBSERVATION_ID` are gone; `largest_mult_id(db)`,
  `pinned_absent_id(db)` and `plan_ranges(..., largest_id=)` replace them). MySQL's
  text is unchanged (capture equal).
- **PostgreSQL's forms.** `COUNT(*)-COUNT(c)`; `IS NOT DISTINCT FROM`; text without
  case as `upper(c) COLLATE "C"` (PostgreSQL 16 refuses `LIKE` on the
  nondeterministic collation, and `"C"` columns are case-sensitive where MySQL's
  `ascii_general_ci` is not); a number's text through `numeric` (a `real` keeps 6
  significant digits as MySQL's FLOAT does, a `double precision` its shortest text);
  `largest_integer` from `INTEGER_LIMITS`: `mult.id` 32,767 and `obs_general.id`
  2,147,483,647 against MySQL's 65,535 and 4,294,967,295, so the pinned absent id
  differs by brand.
- **Observable differences.** A number MySQL writes with an exponent (a FLOAT
  outside 1e-10 to 1e12, a DOUBLE outside 1e-15 to 1e15) is written without one on
  PostgreSQL; only the filter-wavelength error's text shows it. Rows a query does not
  order come back in another order (the param_info duplicate reports, the filter
  groups, `do_recover`'s held and running reads); each only orders log lines.
- **numpy.bool_.** None reaches a write that MySQL accepts: a flag column maps it to
  `Yes`/`No`; a `varchar` column of an observation table replaces any non-`str`; mult
  values and labels are stored as `str`; the `text` and `json` columns' methods return
  `str`. An integer or real column refuses it on both brands (MySQL: error 1366 for
  the `'True'` MySQLdb sends; PostgreSQL: psycopg sends `boolean`, which the column
  refuses). No `numpy.bool_` parameter appears in the import suite's capture. No
  adapter added.
- **Live tests:** `import_tests/test_query_forms_layer.py`, the fixtures of
  `test_rows_layer.py`, one set of expectations on both brands. The after capture
  runs without it, as I7's did.
- The base capture shows 13 errors in `test_unit_layers.py` ("PdsLogger
  pds.opus_import.import_tests already exists") when the whole suite runs in one
  process; the same in the after capture. For I9.

### I9

- **The 13 errors** were a logger collision, not an ordering: `pdslogger` registers
  every ancestor name of a logger it creates, and `test_session_layer.py`'s
  `opus_import.import_tests.session_layer` (added with the brand's first layer,
  `a7370d1a`; `test_ddl_layer.py` and `test_rows_layer.py` followed the pattern) made
  `test_unit_layers.py`'s `opus_import.import_tests` an existing name. Its logger is now
  the leaf `opus_import.import_tests.unit_layers`.
- **One helper each.** `import_tests/tools/brand_sql.py` gives each brand's form of what
  the suite asks (connect, quote, schemas, catalog reads, named locks and their holder,
  `KILL`, time zone, isolation, foreign-key checks, JSON arrays, checksums, key drops);
  `by_brand` carries a form one test alone writes. `golden_io` connects through it and,
  on PostgreSQL, turns MySQL's backtick quotes into double quotes (`requoted`).
  `db_credentials.open_import_db` opens the pipeline's database object on the brand;
  `build_run` writes the brand and database into every run's configuration;
  `schema_copy.clone_schema` copies a schema (MySQL's code unchanged; PostgreSQL's from
  the catalog: collation, enums, tables with identity, rows, keys, sequences, views,
  foreign keys last). `communicate_all` and `run_concurrently` moved to
  `concurrent_steps.py`, bringing `build_run.py` under 1000 lines.
- **MySQL unchanged.** Every MySQL statement text and parameter is the one it was: the
  capture of the I9 tree against `6acf19b1` (with the logger rename alone) differs in
  one stream, `test_mult`'s new connection reading `pinned_absent_id(db)`. The comparer
  normalizes the connection id `KILL %s` takes as a parameter, and
  `test_a_deadlock_is_retryable` and `test_a_lost_queue_importer_in_a_pending_generation_keeps_the_served_rows`
  joined the timing-dependent set (the deadlock's victim; the polls before the holding
  import commits, which the latter's siblings already were). A capture of one tree
  taken twice compares equal.
- **Per-brand expectations, PostgreSQL's:** bulk load by `COPY FROM STDIN`, its
  refusals' texts, and rows its signed integers and ASCII text hold; the upsert test on
  `mult_group` (PostgreSQL upserts only a table whose one unique key is its primary key);
  the first committed chunk is `obs_general`'s (parent-first load), not `obs_files`';
  a string column is collated as the layout's class says, and a `GROUP` field's column
  is a mult id, not text; the index-space budget is None; a dropped key takes its
  `upper()` twin; a table dropped by hand takes its enum types; the carry-over's
  "other character set" is the other collation; whitelist entry `Created new
  (database|schema)`.
- **Not run on PostgreSQL:** `test_every_table_the_import_creates_samples_its_statistics_widely`
  (MySQL's `STATS_SAMPLE_PAGES`; PostgreSQL has no per-table sample) and
  `test_an_earlier_versions_schema_holds_no_generation_and_is_erased_whole` (a schema an
  earlier MySQL import wrote, with `obs_general` a base table; no PostgreSQL schema was
  ever so). Both fail there; skips proposed, not added.
- **PostgreSQL's account** needs to set `session_replication_role` (superuser, or `SET`
  granted on it): the tests that plant a row its foreign keys would refuse set it to
  `replica`.

### I10

- **The comparer** is `benchmarks/pg_compare` (`python -m benchmarks.pg_compare DB:SCHEMA
  DB:SCHEMA`, one server, each side read in one repeatable-read, read-only
  transaction). Structure from the catalog: tables and their persistence, columns
  (order, type, collation, nullability, default, identity and its sequence), indexes by
  definition, constraints by definition, validity and deferrability, the view's columns,
  definition and options, enum labels in order, collations, sequences. Data: per table a
  row count and two 64-bit sums of each row's md5 over a typed text rendering
  (real/double by their IEEE bits, numeric scale-trimmed, timestamps in UTC to the
  microsecond, JSON canonical with keys sorted), and per column its NULL count and sums.
  Exit 0 equal, 1 different, 2 refused. Five expected classes, each in the report with
  its reason: `django_tables` (left out), `identity_restart` (next value only past the
  largest id), `not_null_names` (PostgreSQL 18+ names), `run_facts` (`import_bundle`'s
  and `import_process`'s run columns left out), `unordered_lists`
  (`obs_preview.preview_images`' `viewables` digested with its entries sorted; no other
  list, no other column). Proved by 37 stand-in tests, 27 rendering tests, and 14 live
  tests (16.16 and 19.0) that plant a wrong type, a missing index, another collation, a
  missing row, a changed value, a foreign key's action, an enum order, and in the
  previews an entry changed, missing or repeated, a list inside an entry reordered and
  the same list reordered in a column the class does not name.
- **The preview order.** `obs_preview.preview_images`' `viewables` comes from
  `PdsViewSet.to_dict` (`pdsfile/pdsviewable.py`, rms-pdsfile 1.0.0), which lists a
  Python set and says its order is not stable across processes. Without the class two
  direct imports (`i10p1`, `i10p2`) differed in that column alone, 28495 of 29752 rows,
  none once the lists are sorted; with it they compare equal (exit 0). The import is
  not changed.
- **`bench_import --brand postgresql`** (`benchmarks/import_postgresql.py`) times the
  import into a database of the 16.16 or 19.0 server a `--server-file` names: cold
  restarts per run, rows landed per bundle and the WAL advanced
  (`import.server.wal_bytes`), the schema's bytes, the scope's peak. It refuses to run
  while the harness's MySQL server or another postmaster runs, in `bench_web --brand
  postgresql`'s words. Refused options: `--importers`, `--coordinator`,
  `--register-only`, `--workers-sweep`, `--reuse-schema`, `--memory-scope` (the server
  always runs in its scope), a missing `--database`; a MySQL run refuses `--database`,
  and with `--memory-scope` a MySQL server running outside its scope. MySQL runs gained,
  with nothing the import sends to MySQL changed: `import.server.schema_bytes` (from the
  files), `import.server.scope_peak_bytes` with `--memory-scope`,
  `load_average_1m_at_end`, the environment's `import_holdings`. `compare --brands`
  takes import sessions (`benchmarks/import_brands.py`) and refuses differing commits,
  dirtiness, scenarios, holdings, import keys, skipped steps, budgets or scales, and a
  MySQL session without `--memory-scope`.
- **Test-scale acceptance** (commit `e5a74f87` with this step uncommitted): MySQL
  `i10m1` dumped, reloaded, copied in the application layout into
  `opus_import_i10_copy` and verified clean; `i10p1` imported directly into
  `opus_import_i10_direct`. The comparer exits 0: no difference outside the five
  classes (before the fifth, exit 1 on the preview order alone). The golden suite passes
  on clones of both, 1646 passed each, outcome for outcome.
- **Times by brand**, three sessions each alternating, PostgreSQL 16.16 at MySQL's
  24 GiB budget, every load gate open at once (1.28 to 1.92; 1.14 to 2.69 when the timed
  run began after its warm-up, 1.38 to 2.00 at the end). The PostgreSQL sessions ran with
  the harness's MySQL server idle beside them, which `bench_import` now refuses; with
  test scale and one worker, that makes the table indicative twice over. Ratios
  PostgreSQL / MySQL, every headline metric apart by `compare --brands`: import 0.939
  (380.7 s, 405.6 s), bundle imports 0.951, finalization 0.812, incremental 0.807, the
  largest bundle alone 0.954; the server scope's peak 0.408, the import tree's PSS 1.27,
  the schema's bytes 1.001. (The PSS on PostgreSQL counted the server's backends with
  the importer, which a review of the harness found later; the gate report says so
  beside each such figure.)
- **ID9.** The WAL a test-scale import writes: 823 to 833 MB across the three
  PostgreSQL sessions, against MySQL's redo log 560 to 562 MB.
- **PostgreSQL 19.0**: the four layer tests and the whole suite pass (294 passed, 5
  skipped) once the DDL layer's catalog comparison leaves `NOT NULL` constraint names
  out; a test now swaps one table twice. 19.0 names them from the `__new` table and
  the second swap's take a `1` suffix; nothing fails. A `real` written through
  `numeric` gives MySQL's text on 19.0 as on 16.16.
- **Seen once, not investigated**: six `tests/opus_import/test_import_pool.py` tests
  failed with `BrokenProcessPool` in one gates run (`logs/gates_committed.log` of the
  evidence) while the 19.0 suite ran beside it; they passed in every other gates run.
- **Owed**: complete scale, which needs rfrench's word (one command in the benchmarks
  guide) and was run on 2026-12-21 and 22 (the end of I12's notes), and a timed
  comparison under the restored refusals; a split of
  `benchmarks/bench_import.py`, over 1000 lines before this step and longer after it.

### I11

- **Inventory** (`git grep -l -i -E 'mysql|mysqldump|mysqladmin|MYSQL_' 23e790da --
  src/opus_deploy scripts src/opus_import/import_all.py`, then each hit read, and
  `socket`/`port` in `src/opus_deploy`, which name only memcached): the chain's database
  scripts (`dump_db.sh`, `load_db.sh`) ran `mysqldump`/`mysql` whatever the brand;
  `_write_opus_toml.sh` wrote `brand = "MySQL"` and `database = ""`; the installation
  was `rms-opus` without the driver; nothing in the chain read a brand. `opus_import_all`
  and `opus_manage` take the brand from the configuration. `scripts/import/clone_database.sh`
  and `scripts/automated_tests/*` are MySQL tools by construction (they take MySQL's
  parameters, or write their own MySQL configuration); left as they are.
  `scripts/run-all-checks.sh --import-tests` reaches either brand through the suite's
  `OPUS_TEST_DB_*` variables, so it gains no flag; its comments say so.
- **The model**: on PostgreSQL an OPUS database is a schema of the one database
  `OPUS_DB_DATABASE` names, on each server; each import still makes a new one and a
  deploy still switches by name, so the carry-over (one database, I7) is unchanged.
  `deploy.env` gains `OPUS_DB_BRAND` (absent is MySQL) and `OPUS_DB_DATABASE`; the
  reader refuses another brand and PostgreSQL without a database; the generator writes
  both into `opus.toml` (MySQL's file is byte for byte what it was) and the
  installation is `rms-opus[postgresql]`.
- **Dump and load** (`database/_postgresql.sh`): `pg_dump --schema='"<name>"'
  --format=custom` (the quoted pattern matches the name alone, upper-case `T` and all);
  the load refuses a missing archive, a name over 63 bytes and a schema the peer has
  (saying how to replace one), then `pg_restore --no-owner --no-privileges
  --no-tablespaces -f -` through an awk filter into `psql -v ON_ERROR_STOP=1` with
  `pipefail`, then `ANALYZE` of each table. The filter renames the schema (CREATE
  SCHEMA, qualified names bare or quoted, setval's regclass text, `::` casts), leaves
  COPY rows and comments alone, refuses a transaction statement or a leftover source
  name, and writes `BEGIN;` first and `COMMIT;` only after pg_restore's closing line,
  because `psql -1` commits a script cut short. Password in a mktemp 0600 `PGPASSFILE`,
  `PGPASSWORD` unset, removed on exit.
- **Served database check**: `check_served_database` makes both deploys and the
  incremental update refuse when the served installation's brand or PostgreSQL database
  is not `deploy.env`'s, before anything runs: sessions and carts cannot be carried
  across servers. Reported to rfrench as a decision (keep the refusal, or allow a switch
  without the carry-over).
- **MySQL unchanged**: a trace of the MySQL path through every script, before (`git
  archive 23e790da`) and after, with stand-in clients: every command run, its arguments
  and input, every line printed and every `opus.toml` written are the same; the extra
  `bash -x` lines are builtins alone.
- **Proof on 16.16**: the chain's dump of `opus_import_i10_direct:bench_test_after_i10p1_1`
  (35 MB, 2 s) loaded into `opus_import_i11_load` as `opus3_20261219T120000_1` (6 s);
  `pg_compare` exit 0, identities' next values equal; the Django tables it leaves out
  compared by hand, the same; the golden suite on a clone 1647 passed (I10's 1646 plus
  `test__api_cart_session_id_spellings_are_one_cart` from `9d220bf4`). A second load is
  refused; dropping and loading again loses a planted cart, as the guide says; a dump
  cut short leaves no schema; a dump of the loaded (quoted) schema loads beside it and
  compares equal.
- **CI**: job `import-tests-postgresql` ("Import Tests (PostgreSQL 16)") in
  `run-tests.yml`: a `postgres:16` service (the PostgreSQL project's Debian package,
  configured `--with-icu` from major version 10 on by `postgresql-common`'s
  `server/postgresql.mk`), health check `pg_isready` over TCP, `OPUS_TEST_DB_*` naming
  PostgreSQL, the image's superuser `postgres` and database `opus_import_tests`; the same
  steps as the MySQL job, without coverage or the obs-execution check (that check reads
  the MySQL job's coverage report and fails under CI without it). Coverage stays measured
  and gated by the MySQL job alone; no threshold changed. Its pytest command run locally
  against 16.16 over the socket directory, with `GITHUB_ACTIONS=true`: 297 passed, 2
  skipped, 343 s. `actionlint` is not installed; the YAML was parsed with PyYAML.
- **Gates** on a snapshot of the worktree committed in a scratch repository (the
  tracked-files test needs the new files tracked): every gate passed, 6560 unit tests
  (6506 before the step).
- **The import's statement timeout.** A PostgreSQL import connection asks for
  `statement_timeout=0` in its connect options beside the others
  (`STATEMENT_TIMEOUT_MS`), so a limit set on the account or database for the web
  application does not stop an index build or a `COPY`. Precedence: the installed 16.16
  man pages order only role over database (`ALTER_ROLE(7)`, `ALTER_DATABASE(7)`); the
  installed 19.0 and 18.7 server headers (`include/server/utils/guc.h`, `GucSource`) put
  `PGC_S_CLIENT` ("from client connection request") above `PGC_S_DATABASE`,
  `PGC_S_USER` and `PGC_S_DATABASE_USER`; the live test shows it on both servers. Unit
  test pins the option; `import_tests/test_session_layer.py` reads it back and has
  `test_postgresql_runs_a_statement_past_the_databases_own_limit` (database at 200 ms:
  the import's session reads 0 and a 1 s statement completes, a plain connection is
  cancelled; skips for an account that may not alter the database): passes on 16.16 and
  19.0, fails with the option deleted. The MySQL capture of the import suite at
  `23e790da` and after compares equal (361 tests each). `load_db.sh` sets
  `statement_timeout = 0` before its `ANALYZE` (pg_dump and pg_restore's script set it
  themselves); the chain's dump and load pass under a 50 ms database limit.
- **The web benchmark's reasons** for refusing `--promotion-carts` and `--app-cold-only`
  and for its own `TRUNCATE` of the search tables now state what the code does: a run on
  PostgreSQL runs no step of the side's `opus_import`, and serves a copy of a MySQL import
  beside which no update is made. `not_applicable` and `replaced_steps` are neither pinned
  (`results.PINNED_ENVIRONMENT_KEYS`) nor matched or shared by `compare`
  (`MATCHING_ENVIRONMENT_KEYS`, `web_brands.SHARED_KEYS`), so files with the old wording
  compare as before.
- **The CI job's two skips**, from its command run again with `-rs` (298 passed, the
  statement-timeout test among them, 2 skipped): `test_every_table_the_import_creates_samples_its_statistics_widely`
  (InnoDB's `STATS_SAMPLE_PAGES`, which PostgreSQL has no setting for) and
  `test_an_earlier_versions_schema_holds_no_generation_and_is_erased_whole` (a schema
  only an earlier MySQL import wrote), the two I9 names.
- **Owed**: no step has been run as an account that is not a superuser.

### I12

Fixes from review B, with evidence in `port_evidence/import_i12/fix_b/` (its README).

- **The comparer reads the whole schema.**
  - Added comparisons:
    - each table's storage parameters (TOAST's too), access method, tablespace,
      replica identity, row security and its forcing, `OF` type, parents, partition
      key and bound, owner and ACL;
    - each column's statistics target, storage, compression, options, ACL and
      inheritance;
    - each index's tablespace, clustering, replica-identity use and statistics targets;
    - each constraint's deferral, `NO INHERIT`, inheritance and enforcement;
    - triggers with their enabled state, rules, policies and extended statistics,
      per table and view;
    - each sequence's cache, persistence, owner and ACL;
    - the schema's owner and ACL;
    - every comment and security label on the schema or anything in it.
  - Every other object of the schema is keyed by `pg_identify_object` with its
    definition, owner and ACL (`benchmarks/pg_compare/_objects.py`). An object on one
    side alone is therefore a difference.
  - The catalog accounting on 16.16 and 19.0 is `catalogs/ACCOUNTING.md`. It covers what
    is not compared and why: planner statistics, dependency records, physical counters,
    shared and database-wide objects, and the `pg_attver` attribute option.
  - Both servers stamp `pg_attver` on every column. It is reserved by
    `ATTRIBUTE_VERSION_ATTOPTION` in 19.0's `catalog/pg_attribute.h`, and pg_dump does
    not write it. Comparing it gave 507 differences between two loads of one DDL.
  - On 18 and later, NOT NULL constraints are compared by column, with everything but
    the name. A virtual generated column reads `VIRTUAL`.
  - Live tests (with the `copy_record` cases below): 16.16 114 passed and 4 skipped
    (the 18+ cases); 19.0 118 passed. Before `copy_record`, 111 + 4 and 115. Against
    `ff258ef0`'s comparer, 65 of them fail. The reviewer's `plant.sql` gives 14
    differences on each server.
- **Row rendering.**
  - Infinite dates and timestamps render as `infinity` and `-infinity`. Finite ones
    carry their era, so BC dates no longer match their AD twins. `json` is compared by
    its text.
  - A table-driven live test of pairs checks each type: rendered alike exactly when
    `IS NOT DISTINCT FROM` holds. The exceptions, all deliberate, are:
    - the float types render by bits: `-0` and `0` differ, `NaN` equals `NaN`;
    - `json` renders by text;
    - jsonb numbers compare by value.
  - Arrays, `interval`, `time` and `timetz` are refused, as before.
- **The copy's completion record: a sixth class, `copy_record`** (ruled by the
  coordinator).
  - With the widened comparer, copy against direct found one difference: the copy's
    schema comment. That comment is the completion record `brand_copy` writes
    (`_postgres.py`, `COMMENT ON SCHEMA`); the direct import has none.
  - The class leaves the schema's own comment out only on a side where `brand_copy`'s
    own reader, `benchmarks.brand_copy._record.read_completion`, reads it as a record.
    It notes each such side with the record's `finished` time.
  - Two records are not compared. A schema comment that is not a record is compared on
    either side, and so is every comment on what is in the schema.
  - Unit tests cover:
    - a record on either side or on both;
    - three kinds of non-record against none, another comment, or a record, each way
      round;
    - other comments still compared.
  - Live tests cover a record on one side (equal), a non-record on one side
    (different), and a record against a non-record (different). They pass on both
    servers.
- **Proof on 16.16**, with the final comparer:
  - copy (`i10m1`) against direct (`i10p1`): exit 0. The classes applied were:
    - `django_tables`, 20 objects;
    - `identity_restart`, 8;
    - `run_facts`, 3;
    - `unordered_lists`, 1;
    - `copy_record`, 1 (the copy's side).
  - p1 against p2: exit 0.
  - p1 against I11's loaded schema: exit 0. Owners and ACLs are equal in all
    three.
- **The rename filter.**
  - The filter reads the script as psql does: literals (with `E''`), dollar bodies,
    quoted identifiers, comments, backslash commands, and COPY rows only after a COPY
    that starts a statement.
  - Inside a literal it renames only `setval('<schema>.<seq>', ...)` and
    `nextval('<schema>.<seq>'::regclass)`. These are the only forms in real 16/19
    restore scripts, with 17 `setval` lines at test scale. Any other literal, body or
    backslash command naming the source is refused, and so is a script that ends
    inside one.
  - gawk and mawk give the same bytes. On the real script the output is byte-identical
    to the old filter's.
- **Versions.**
  - `load_db.sh` now runs `postgresql_versions_fit` before loading anything. It refuses
    a peer whose major version is older than the archive's "Dumped from database
    version", and a peer older than `pg_restore`.
  - The second refusal follows from 19.0's `pg_restore`, which writes
    `SET transaction_timeout = 0;`; 16.16 rejects that and the load rolls back.
  - The rule as documented: the peer runs the first server's major version or later,
    and the clients sit between the two; the peer's own clients always fit.
  - Sources: the 16.16 `pg_dump(1)` notes (dumps load into newer servers; an older
    major is not guaranteed; pg_dump cannot dump a newer server) and the
    `newer_client.log` run.
  - Real runs (`version/`): 19 clients into 16 refused; a 19 dump into 16 refused;
    16 into 19 and 16 into 16 load.
- **Served-database check.**
  - The comment says brand and, on PostgreSQL, database; never the host.
  - A deploy into a fresh root proceeds with `deploy.env`'s brand and carries over
    "(none)". The refusal and the deployment guide say that another brand or database
    is deployed into an installation root of its own, and that sessions and carts are
    not carried between them.
  - `deploy_new_code_only.sh`'s advice is now "Correct deploy.env.", because the full
    deploy would refuse as well.
- **Authentication.**
  - Every client connects as `OPUS_DB_USER` to `OPUS_DB_HOST` with the password.
  - Ubuntu 24.04's packaged `pg_hba.conf` (postgresql-common 257build1, read from the
    `.deb`) gives `local all all peer`, so a socket-directory host is refused unless the
    Unix account has the database account's name.
  - A throwaway 16.16 cluster confirmed both the refusal and the fix
    (`local opus opus scram-sha-256` above the peer line).
  - The installation guide and `deploy.env.template` now say so. The guide's paragraph
    on a second server reached over the network (`listen_addresses`, a `host` line)
    rests on the packaged defaults and was not run.
- **MySQL unchanged**: I11's trace of `ff258ef0` against the worktree has every record
  the same, and `compare_traces.py` exits 0.
- **Gates** on a snapshot: every gate passed, 6643 unit tests (6560 before the fixes).

Fixes from the reviews of the import itself, with evidence in
`port_evidence/import_i12/fix_a/` (its README).

- **Capture tool.** `import_tests/tools/sql_capture/` is now five modules: `hook.py`
  (recording), `plugin.py`, `normalize.py` (per-line normalizers, the clock window, lock
  names), `reading.py` (a capture read back as streams, with each `LOAD DATA` file's
  normalized digest), `timing.py` (how the scheduler-decided tests are compared) and
  `compare.py` (the comparison and the report). The hook records each connection's
  arguments with the password replaced by `<PASSWORD GIVEN>`, `close()`, each loaded
  file (digest, lines, bytes, a gzip copy under `infiles/`), and an exit line per
  process; the plugin writes the run's time window to `run.json`.
- **What two runs of one tree differ in** (two captures of `3fdda876`): pipeline lock
  polls (`IS_USED_LOCK` + commit), the suite's own waiting connections, killed processes'
  last statements, which importer took which bundle (bundle ranges, process ids), the
  mult-id race (mult ids, `disp_rank`, mult ids in loaded files and in `partables` /
  `table_names`), a mult insert that lost its race and rolled back, and session expiry
  times (clock plus an age). Everything else is equal once the run's window masks clock
  readings.
- **Timing classes.** Polling tests (7) are compared stream by stream after an explicit
  poll allow-list; racing tests (5, incl. `test_a_deadlock_is_retryable`) in a bounded
  form: text set, transaction-unit set, per-text parameter sets with named masks, named
  uncompared parameter texts, one optional unit. The report counts every removal, mask
  and exclusion per side.
- **Clock masking** applies only to a time inside the recorded window; the mark keeps
  zone (UTC/local), naive/aware and tz, and text layout. Without a window nothing is
  masked. Session expiry is masked only in writes to `django_session`.
- **Lock names** are resolved to their purpose from the schemas in the capture
  (`register`, `generation`, `generation_sole_writer`, `importer:<n>`); others are
  numbered per connection. `CREATE_TABLE_LOCK` is PostgreSQL's and does not appear.
- **Rename check (PostgreSQL).** `_rename_tables_statement` reads each table's indexes,
  foreign keys out, owned sequences and enum types (`TABLE_OBJECTS_QUERY`) and compares
  with `named_objects(layout)`; a difference raises `ImportDBError` naming table and
  objects before anything is renamed. A table an earlier pair produced, or one the
  catalog lacks, is not checked.
- **View refusal.** SQLSTATE 42P16 from `CREATE OR REPLACE VIEW` becomes an error saying
  the view in the schema was not made from this release's `obs_general` table schema.
- **Update text guard.** `ImportDBRows._check_assigned` (no-op base) runs before
  `update_row` and `conditional_update`; PostgreSQL's runs `_check_text`. The first
  update on a table now reads its write columns (cached).
- **`bundle_number`.** Only `import_bundle.bundle_number` holds it (identity, primary
  key, part of the `(state, size_estimate, bundle_number)` index); no other schema
  column references it and no code casts it. Widened to `integer` through
  `WIDENED_INTEGER_COLUMNS`; its identity sequence follows the column type.
  `docs/user_guide_installation.rst` "The ids have signed ceilings" is outside this
  part's paths and still names only the mult id, observation id and `obs_files.size`.
- **Left as they are (B10):** a backslash in an enum value, and a default longer than
  its column, are not refused by the layout.
- **Layout refusals (B10).** `described_foreign_key` refuses a key over more than one
  column (no packaged schema has one). `default_literal` refuses a `real` default that
  is not finite (nan, inf) and an integer default `int()` refuses (e.g. `'1.0'`), as
  `LayoutModelError` naming table, column and value.
- **Locks and streams (PostgreSQL).** `_run_statement` rolls back on any exception
  outside a transaction, interrupts included; freeing a lock and `holds_named_lock`
  first roll back an aborted transaction; `stream_select` rolls back on a fetch error
  or an early close outside a transaction.
- **MySQL.** Before vs after captures: see the evidence directory `import_i12/fix_a`.
- **Comparer allowances added from two runs of the finished tree.** A coordinator's
  recovery pass that locks a bundle row and finds its importer not lost is a poll (a
  connection that only opened and did that is removed whole); the suite's chunk and
  leave-importing waits are polls; which of `test_a_deadlock_is_retryable`'s two
  transactions is rolled back is not compared (`VICTIM_UNITS`); a session expiry given
  as a `datetime` is masked, naive kept apart from aware.
- **Concurrent view creation on PostgreSQL.** Several `--join` importers can each run
  `CREATE OR REPLACE VIEW obs_general` on a schema without the view; one fails on
  `pg_type_typname_nsp_index`. Seen once in two 16.16 runs of the finished tree; the
  view's creation was not under the `create_table` advisory lock. Fixed below.

Concurrent creation, with evidence in `port_evidence/import_i12/race/` (its README).

- **The view race.** `CREATE OR REPLACE VIEW` of a view the schema lacks inserts the
  view's row type into `pg_type`; of two sessions doing it at once the second fails on
  the duplicate. `create_obs_general_view` took no lock, and with `ignore_if_exists`
  `create_table` reaches it on every connection whose table-name cache lacked
  `obs_general`, so every `--join` importer starting at once on a new schema creates
  the view. The repair branch (table there, view absent) raced the same way. A
  generation command's re-creation runs under the generation lock and cannot meet
  another creator, and takes the same lock anyway.
- **The schema race.** `_use_schema` checked `pg_namespace` and then sent
  `CREATE SCHEMA` with no lock; connections opened at once on an absent schema failed
  on `pg_namespace_nspname_index`.
- **Other DDL of concurrent importers.** Enum types, the collation, identity sequences
  and tables with their indexes and foreign keys were already in one transaction behind
  `pg_advisory_xact_lock` of the `create_table` key. Finalization's `CREATE INDEX` and
  `ADD CONSTRAINT` take no lock: one finalizing invocation runs them, and the index
  workers build different tables. MySQL's `_use_schema` has the same check-then-create
  shape and is left as it is.
- **The fix, in the PostgreSQL brand alone.** `_creation_lock_statement` gives the
  advisory statement; the view's transaction sends it first on both paths (unbounded
  through `lock_wait_lifted`, bounded through `_execute_waiting_for_locks`, where
  `lock_timeout` bounds the advisory wait as well: SQLSTATE 55P03 after the bound on
  16.16 and 19.0). `_use_schema` takes the session named lock `create_schema` when the
  schema is absent, looks again, and creates it only if still absent; a schema that
  exists takes no lock.
- **Lock order.** A generation command's named lock, then the creation lock (one
  statement's transaction), then the view's own lock; registration takes `register`
  before the creation lock. A transaction holding the creation lock waits only for
  relation locks, and no table or view is created inside a caller's transaction.
  `create_schema` is taken only in the constructor, on a connection holding nothing.
- **Test tool.** `uncommitted_writes_query` on PostgreSQL counted any session holding a
  transaction id, which a table's creation or an automatic `ANALYZE` also holds, so
  `test_no_reader_sees_an_importer_before_it_holds_its_lock` once read
  `import_process` before it existed. It now also requires a granted
  `RowExclusiveLock` on a table of the schema.
- **Proof.** The new live tests fail on the tree before the fix in every run (five on
  16.16, three on 19.0) and pass in five runs on each after it. The concurrent,
  coordinator and generations tests together pass ten runs in a row on 16.16. The
  whole import suite: 415 passed, 9 skipped on 16.16; 419 passed, 5 skipped on 19.0.
- **MySQL capture.** Two captures of the fixed tree compare equal with each other and
  with a second capture of the tree before the fix. The first capture of the tree
  before the fix differs from all three in two timing-dependent places the comparer
  does not mask: one more `IS_USED_LOCK` poll sent by a test, and one more connection
  opened by a `--join` importer before the test killed it.

**External reviews.** The stage was reviewed locally by the CodeRabbit CLI and by astra
in three batches of at most 100 changed files each: the import code, the tests and the
harness, and the deploy chain with the guides. CodeRabbit reported 0, 17 and 9 findings
and astra 12, 9 and 7. Each finding was reproduced before it was fixed, by three agents
working by area, and what was not real or was declined is said below with its reason.
Six of astra's findings on the first batch were artifacts of the split, a caller in
another batch read as not updated, and each was confirmed against the whole tree.

*The import code, its tests and guides.*

Fixes from the external reviews of the import code, its tests and guides, with evidence
in `port_evidence/import_i12/ext_x/` (its README).

- **Packets within PostgreSQL's parameter limit.** A statement binds at most 65,535
  parameters (`MAX_BOUND_PARAMETERS`, PostgreSQL connection module). `ImportDBRows` asks
  `_packet_rows(column_count)` for a packet's rows; the base gives `INSERT_PACKET_ROWS`
  whatever the width (MySQL unchanged), PostgreSQL's gives
  `min(INSERT_PACKET_ROWS, 65,535 // columns)`. Covers `insert_rows`, `upsert_rows` and
  PostgreSQL's `insert_rows_keeping_existing` (now in packets too). At 1000 rows a
  packet, `obs_ring_geometry` and `obs_surface_geometry_target` (and the body tables its
  template makes) passed the limit (`wide_tables.py`); they mattered on the INSERT path
  (`bulk_load = false`, read-only, a refused chunk) and upserts.
- **Id lists as one array.** `ImportDBSuper.in_values_condition(column, values)`: base
  `<c> IN (%s,...)` with a placeholder per value (MySQL's text and parameters exactly as
  before); PostgreSQL `<c> = ANY(%s)` with the list as one parameter. Used by
  `restore_retired_rows`, `delete_observations` and the duplicate step's retirement,
  whose chunks are `transaction_rows` (default 100,000). Other placeholder lists are
  bounded far below the limit and left: a 1000-id constant chunk in finalize-mult, the
  mult field ids, the bundles an invocation names, the states.
- **Cart repointing ignores case on PostgreSQL**, as MySQL's collation does and as
  duplicate detection and session carry-over already did: both sides of the `opus_id`
  join are `folded_text`.
- **Declined:** `quote_identifier` mapping a schema named `obs_general` to
  `obs_general_rows` -- MySQL's does the same, and both docstrings say no column or
  schema has that name.
- **The suite removes only what it made.** The comparer tests record which of their
  database objects (publication, foreign-data wrapper, server, extension `citext`)
  existed before; a test that would make one that exists skips, and teardown drops only
  what the test made, CASCADE only for the server (its foreign tables are the test's).
  The `statement_timeout` test puts back the database's own setting, or none.
- **Session-leak query** left counting the database's `opus_import` sessions: no sound
  way to scope it (another session's schema is not visible; the import names its
  `application_name`; a socket client's pid is not shown). The testing guide now asks
  for a database of its own and says why.
- **Unit tests** strengthened: the stand-in keeps each statement apart from its
  parameters; the live-transaction unlock and `commit=False` tests assert the events and
  a failure; the credentials default test unsets the brand and database variables.
- **Guides:** foreign-key checks during a bundle's load by brand (steps guide, two
  places); the type mapping's reverse need not give the schema's `field_type`
  (extending guide); all three MySQL type references (table schemas guide); the new
  hooks in the database guide.
- **MySQL unchanged:** captures of `b72600d4` and the tree differ only in the three new
  live tests (only in the second capture).
- **Gates:** every gate passed, 6705 unit tests.
- **Live (16.16 and 19.0):** 65,535 bound values accepted, 65,536 refused; the three new
  rows-layer tests fail on the head and pass on the tree; the comparer and timeout tests
  leave planted database objects and settings as they were (the head removed them all).
  EXPLAIN at 1.5M observations: `= ANY` with 70,000 ids uses `obs_general_rows__pkey`
  (and `obs_ring_geometry__pkey`, by the planner's choice on 19.0, with sequential scans
  off on 16.16); the folded repoint uses the `upper()` twin index. Whole suite: 16.16
  418 passed, 9 skipped; 19.0 422 passed, 5 skipped.
- **Privileges measured** as a role bound to the database: CREATE on the database and SET
  on `session_replication_role` suffice but for tests that now skip naming the privilege
  (the timeout test: owner or superuser; the comparer's every-kind test and planted
  foreign table and operator family: superuser). Without the SET grant ten tests fail.
  The testing guide says so; the CI job's comment now gives the real reasons it runs as
  a superuser. The comparer test's `{role}` is the server's `current_user`.

*The benchmark harness and the schema comparer.*

Fixes from the external reviews, the harness's part, with evidence in
`port_evidence/import_i12/ext_y/` (its README).

- **The PostgreSQL import bench drops only what it may.**
  - A copy `brand_copy` loaded keeps the MySQL schema's name, which is a direct run's
    name for the same scale, side and session. A run now refuses to drop, or clone into,
    a schema whose comment is a copy's completion record (`read_completion`). The message
    names the schema and says to import into another database or drop the copy
    deliberately. Any other schema of the name is dropped as before.
  - PostgreSQL cuts a name longer than 63 bytes. The database name is refused before
    anything is read. Every schema name the command would make is refused before the
    first run: the warm-up's, and each index's with `_largest` and `_incremental`. The
    check is `check_session`, a hook that does nothing on MySQL. `drop` and `clone`
    check again for each schema.
- **Whole seconds for the append's clock.** `_server_now` and the wait before an
  append read the PostgreSQL clock to the second, as the registry records a start.
  Before, an append claimed in the same second as the reading was taken for stale rows.
- **`import_measurement`.** Every import command records the `memory.max` of its
  server's scope, null for none. It is pinned in the result file, as `web_measurement`
  is. `compare --brands` requires it, with a limit, on each file. A file whose import
  runs predate it is refused there.
- **`compare --brands` summarizes full imports alone.** Unfinalized and finalize-only
  runs no longer enter the figures.
- **The comparer.**
  - The `identity_restart` rule applies only where both sides' sequences belong to
    identity columns. Any other sequence, a serial's among them, is compared whole. A
    sequence owned on one side alone is reported, and the report completes.
  - Schema qualifiers are removed token by token (`benchmarks/pg_compare/_sql_text.py`).
    String literals, quoted identifiers and dollar-quoted bodies keep their text.
  - The digest query's aliases are all generated (`r<n>`, `i<n>`, `row_text`), so a
    column cannot collide with them.
  - `numeric(p,-s)` is digested.
  - A cycling sequence's next value wraps at its bound.
  - A report file that cannot be written gives exit 2, with a message.
  - Live tests: one case for each of these (`_READ_CASES`). 16.16: 121 passed, 4
    skipped; 19.0: 125 passed. Against `b72600d4`'s code the seven new cases fail on
    both, the rest pass (114 + 4, 118).
  - The i10 copy against the i10 direct import of session p3, on 16.16: exit 0 with
    the comparer of `b72600d4` and with this one, the reports identical.
- Live checks of the bench, without an import: `_server_now` took 0 of 20 appends
  claimed in its second for reloads before the fix and 20 of 20 after. The copy guard
  refuses `drop`, `clone` and `check_session` on a schema carrying a completion record.
- Unit tests: 6765 pass with every gate green. On the base code, 37 of the new and
  changed tests fail, and two new files cannot be imported.

*The deploy chain.*

Fixes from the external reviews of the deploy chain, with evidence in
`port_evidence/import_i12/ext_z/` (its README).

- **The source schema is read from the archive's CREATE SCHEMA, not from `pg_restore
  --list`.** The list writes `SCHEMA - <name> <owner>` with neither quoted, so an owner
  such as `opus owner` made the old parse read `served opus`, the filter renamed
  nothing, and the load committed `served` on the peer and reported success.
  `dumped_postgresql_schema` now takes the schema entry's id from the list and has
  `pg_restore --use-list=/dev/stdin --file=-` restore that entry alone, reading the
  identifier from its `CREATE SCHEMA` (bare, or quoted with `""` undoubled). The filter
  also writes `COMMIT` only once it has replaced the source's `CREATE SCHEMA` with the
  target's, so any wrong source name now rolls back and fails ("creates no schema").
- **The filter compares the two names as text.** `renaming = (source "") != (target "")`;
  both gawk and mawk had read `001`/`1`, `1`/`1.0`, `10`/`1e1` as equal. The filter's
  other comparisons each have a string constant or a substr/concatenation on one side,
  so none is numeric. The `CREATE SCHEMA` line is now written as the target's whether
  renaming or not.
- **Every client gets `--dbname="dbname='<name>'"`** (`postgresql_dbname`, a backslash
  and a quote escaped), at all five pg_dump/psql calls; a bare `--dbname` holding `=` or
  starting `postgresql://`/`postgres://` is a connection string to libpq (shown with the
  16.16 clients: `invalid connection option`, or the URI's host replacing `--host`).
  Chosen over refusing such names because it is literal for every name, and the web
  application and the import already accept them.
- **One rule for a load's target**, `postgresql_schema_name_is_usable`: 1 to 63 ASCII
  letters, digits and underscores, the import's `quote_identifier` rule (which also
  keeps a name out of `$user`). It replaces load_db.sh's byte-length check.
- **The deploy reader refuses an `OPUS_DB_DATABASE` over 63 bytes** on PostgreSQL, as
  the configuration loader does.
- **`check_served_database` compares like with like**: deploy.env's database escaped by
  `toml_escape` (the generator's rule, now also in `_promote_steps.sh`), evaluated only
  on PostgreSQL. The generator's round-trip name `opus "served" \ db` was refused on the
  second deploy before.
- **Not real**: a failed `pg_dump`, a rolled-back load and a failed `ANALYZE` all exit
  non-zero already (`set -e`); tests now pin each, the last with its "is loaded" text.
- **Declined under the ruling**: the host is not compared by `check_served_database`.
  Before this work the MySQL chain had no served-database check at all and always
  wrote deploy.env's `OPUS_DB_HOST`; the guide says "The host is not compared."
- **Live (after the servers came back), on 16.16 and 19.0, through the chain's own
  scripts, b72600d4 against the fix**: owner with a space (b72600d4 committed `served`),
  `001`→`1` (b72600d4 created `"001"`), a database `opus_import_i12z_a=b'c\d` (b72600d4:
  `invalid connection option`), a `postgresql://127.0.0.9:1/...` name (b72600d4 went to
  127.0.0.9; the fix asks the configured socket for that literal name), `opus-copy`
  (refused before any client), a 66-byte name over an existing 63-byte one (b72600d4
  dumped the truncated database). pg_compare: plain, number and dbname copies exit 0;
  the owner copy differs only in the schema's owner and privileges, by design, and is
  exit 0 with the source's owner set to the loading account. Test-scale filter parity
  remade: gawk = mawk = b72600d4.

*The merged tree* (`50f4618a`: the web-app branch and the three fix branches merged),
with evidence in `port_evidence/import_i12/merged/` (its README):

- Every gate passed, 6811 unit tests. One gate run of the import fixes' tree failed six
  tests of `tests/opus_import/test_import_pool.py` with a pool worker ended abruptly,
  under a machine load of about 11; the tests alone and the unit suite again passed.
- The whole import suite: 425 passed, 9 skipped on 16.16; 429 passed, 5 skipped on 19.0.
  One test, which sends SIGINT to its own process, was run again in the foreground on
  both: the driver had started the suites as background commands of a shell without job
  control, which start with SIGINT ignored.
- MySQL: the capture of the merged tree equals the capture of the import fixes' tree,
  and differs from `b72600d4`'s only in the three new rows-layer tests, which only the
  later capture holds.

*The test-scale acceptance of the merged tree* (2026-12-21, at `e5fc7f03`, whose code is
`50f4618a`'s), with evidence in `port_evidence/import_i12/final/` (its README):

- A MySQL import of the test holdings (session `i12m2`), its dump, reload, copy into
  PostgreSQL 16.16 and verification (`i12c2`), and an import made directly into
  PostgreSQL 16.16 (`i12p2`): every step exited 0.
- `pg_compare` on the copy against the direct import exited 0: 48 tables, one view and
  four enum types on each side, 38 tables digested, 1,449,527 rows on each side.
- The golden suite on a clone of each: 1,647 passed on both, and the two lists of
  outcomes are the same. The test more than at I10 is one the reviews added.
- The two sessions were not timed against each other: no load gate, and the PostgreSQL
  server ran on a 6 GiB budget beside MySQL's 24, which `compare --brands` refuses.
- **A correction.** A first attempt, on `b72600d4`, was stopped during the MySQL
  import's warm-up because every invocation waited about 618 s before it connected to
  the database, and that was put down to the holdings' file server. The file server was
  not at fault: a search of the whole file system that an agent of this work had left
  running since 2026-12-19 was walking the holdings. With it ended, the same listing
  went from 50 to 100 s to 0.15 s. The timed sessions of I10 ended before the search
  began. Every brief to an agent now forbids a search rooted above the repository and
  asks for a check that no process is left behind.

*rfrench's rulings of 2026-12-21.*

- The complete-scale comparison is to be run, over the 30 GB this work may otherwise
  use, on a quiet machine.
- The deploy chain keeps its refusal of a load across brands or databases, and gets no
  flag that overrides it.
- A test is to tie `SCHEMA_VERSION` to the contents of the schema files. It is
  `tests/opus_import/test_table_schema_record.py`, with its record beside it and a
  section in the table schemas guide (`bd5043c8`). The schema files and the dictionary
  data of this branch equal `main`'s, so nothing in them calls for a new version.

*Complete scale* (2026-12-21 and 22, at `bd5043c8`), with evidence in
`port_evidence/import_i12/complete/` (its README). The gate report has the figures.

- A MySQL import (session `i12cm2`), its dump, reload, copy into PostgreSQL 16.16 and
  verification (`i12cc1`), and an import made directly into PostgreSQL 16.16
  (`i12cp1`): every step exited 0. Each import held 985 bundles and 1,627,081
  observations.
- `pg_compare` on the copy against the direct import exited 0: 48 tables, one view and
  four enum types on each side, 38 tables digested, 72,599,897 rows on each side.
- The whole import took 6,311 s on MySQL and 5,044 s on PostgreSQL (0.80), in one
  session a brand, by the one-process mode with a pool of 24 workers.
- **The MySQL server ran with no memory limit.** A first session (`i12cm1`) with the
  server in the harness's 24 GiB scope failed: the kernel killed the server during a
  key build of the finalization. The buffer pool is three quarters of the budget and
  the import sizes a key build's sort at a quarter of the pool, up to 4,294,967,295
  bytes, as on `main`; together they pass the limit. With the limits unequal,
  `compare --brands` refuses the two result files, and the table of the brands was
  rendered from them by a script of the evidence directory.
- **Not run**: `opus_import_all` with several importers on PostgreSQL at this scale.
  `bench_import` refuses its parallel modes on PostgreSQL, because their checks of
  the registry and the queue are statements of MySQL.
- Put to rfrench: whether the harness's limited MySQL mode should leave room for the
  key builds; whether the same sizing is a risk on a production server; and whether
  the parallel modes are to be added to the PostgreSQL bench and timed.

*rfrench's rulings of 2026-12-22*, on the three questions: the harness's limited MySQL
mode is to leave room for the key builds; the sizing is not a risk in production; and
the parallel sequence is to be timed on PostgreSQL.

*The harness changes and the runs with six importers* (2026-12-22), with evidence in
`port_evidence/import_i13/` (its README). The gate report has the figures.

- `7e9ae12a`: `bench_import --coordinator` and `--importers` run on PostgreSQL, the
  bundle registry read from the PostgreSQL schema; each queue importer's configuration
  names the server the run writes to, which it had not. A MySQL server started in its
  memory scope has five eighths of the budget as its buffer pool; one started without
  the scope keeps three quarters. The pool's size is held to one value among one
  server's sessions of a comparison of brands, and within a result file and between
  compared results where both record one: a run or a pair is refused when both record a
  pool size and the two differ, and a result that records none is not checked.
- `dc35e296`: the fixes of the reviews. CodeRabbit and astra both found that a command
  which records the server's settings and then restarts it could record one pool and
  measure with another; every such command now refuses that server. astra found that
  the brand probe's comparison mixed pools; it refuses them. A second CodeRabbit
  question, whether result files without a recorded pool still load, was checked
  against the code and needed no change.
- Every gate passed at `dc35e296`, 6,868 unit tests. Test-scale sessions with six
  importers exited 0 on both brands.
- Complete scale, six importers and 24 workers: an untimed PostgreSQL session on the
  6 GiB server (`i13cq1`), then timed sessions on MySQL in its 24 GiB scope (`i13cm1`,
  2,902 s) and PostgreSQL in its (`i13cp1`, 2,182 s; 0.75). Every one exited 0, and
  `compare --brands` accepts the timed pair. The importers' phase took 1,722 s and
  1,765 s; the finalization 975.9 s and 220.6 s.
- An import by several importers numbers its mult ids by arrival, so `pg_compare`
  reports it different from an import by one process. Compared with each id read as
  its value (`mult_compare.py` of the evidence), the two six-importer imports are the
  same, and each differs from the one-process import only in `mult` and `obs_profile`,
  by the case of three values of `obs_profile.quality_score`. MySQL shows the same
  difference between its one-process and six-importer imports, the six-importer import
  of 2026-12-17 by the code before this work included.
  The spelling is filed as issue 1602.
- `pg_compare` over every table, the one-process PostgreSQL import against the timed
  six-importer one, exits 1 with 46 differences: the `import_process` objects, the
  rows and columns of the tables that hold mult ids, and `mult.value` for the
  spelling. Nothing else differs.

*Pushed* (2026-12-22, on rfrench's word). The stage's parts do not pass the gates one
by one: the import code, its suite, its guides and three harness modules change
together, and that is more than 100 files. So one pull request carries the whole
stage, and three more show the same tree in parts of at most 100 files for review
only, each with the whole tree as its head and the tree without its part as its base.
The first run of the test workflow on the branch found that the MySQL job's coverage
measurement, taken alone, falls under the floor; `4a605006` has both import jobs
measure and a third hold the floor on the two combined. The gate report's "On GitHub"
has the figures.

*Reviewed* (2026-12-22). CodeRabbit reviewed two of the three parts.

- The import code, five comments. `5be31e7e` quotes a schema as it is named rather
  than through the table-name mapping, and sets a table's next id under a table lock
  in one transaction. Two docstrings were corrected with the behavior left as it is on
  main. One was declined: widened integer columns are missed under a swap name, and no
  path builds those tables under one.
- The import suite, its tools and the deploy chain, eleven comments, each reproduced.
  `328a47c4`: the suite's brand is read in any case; the golden generator carries the
  brand and database; the read-only check compares every stored column; the DDL tests'
  lock holders say when they hold; the statement capture tool writes records whole,
  masks a `change_user` password, names a lock with its schema, refuses a path that is
  no capture, and pairs killed streams as a largest matching; the PostgreSQL load's
  refusal of a schema named as one of its objects says what it loads under, with what
  is refused unchanged.

*The pool tests.* The six `tests/opus_import/test_import_pool.py` failures noted above,
once as not investigated and once as under load, were neither chance nor load. They
failed twice more on GitHub, in one unit job each time, and not on main. The
PostgreSQL brand's stand-in connection reported socket descriptor 7. A stand-in
outlives its test until it is collected (one was alive after
`test_importdb_postgresql.py` and three after `test_importdb_postgresql_ddl.py`, in one
test process), and a pool worker closes the descriptor of every import connection the
process it was forked from holds. A worker that closes the pool's call queue or result
pipe computes nothing, which is what the six tests reported. With stand-ins naming the
pool's own descriptors held alive, the same six tests fail before `ddba60e4` and all
pass after it: the stand-in now reports a descriptor no process holds, and the pool
tests fork from a process that holds no import connection. What descriptor 7 was in
the failed jobs was not observed.
