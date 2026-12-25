# What is MySQL-specific in OPUS: an inventory for a PostgreSQL port

Step S2 of `plans/archive/2026-12-16_postgresql_probe_plan.md`. This is a read-only survey of the
tree at the `pg-probe` branch point (`main` plus the plan). It feeds decision D2 (sqlglot
or hand-written rules for the statement translator) and decision D3 (the type map, and
how text keeps MySQL's comparison and ordering). It makes no recommendation on whether to
port.

## How to read this

Each group says:

- **what** the construct is and **where** it lives;
- the **command** that regenerates the list, with any count measured by that command;
- the **PostgreSQL** equivalent, and what PostgreSQL does better or worse there;
- a **class**:
  - **mechanical**: a rewrite with one obvious answer;
  - **design decision**: the options are named;
  - **search risk**: a port could change which rows a search returns, their order, or a
    value shown. Each one comes with one concrete example from the code or the capture.

Every command runs from the repository root. A count with no command beside it is not
given. "Unverified" marks a statement about PostgreSQL that comes from recollection rather
than a check against a running server. Step S1's build is the server to check it against.

Two helpers are used throughout. The first counts the statements in the capture whose text
matches a Python regular expression (`ALL` counts every statement):

```bash
cap() { python3 -I -c 'import re,sys; t=open(sys.argv[1]).read(); s=[re.sub(r"(?m)^-- block:.*$","",b) for b in re.split(r"(?m)^-- statement: connection \d+$",t)[1:]]; print(len(s) if sys.argv[2]=="ALL" else sum(1 for x in s if re.search(sys.argv[2],x)))' benchmarks/scenarios/queries.sql "$1"; }
```

The second lists a schema file's columns:

```bash
cols() { python3 -I -c 'import json,sys; [print(c["field_name"], c.get("field_type"), c.get("field_charset",""), "NOT NULL" if c.get("field_notnull") else "NULL", c.get("field_key","")) for c in json.load(open(sys.argv[1])) if "field_name" in c]' "src/opus_import/table_schemas/$1.json"; }
```

## Summary

| # | Group | Class |
|---|---|---|
| 1 | Import database layer (`opus_import.importdb`) | mostly mechanical; design decisions on databases-as-schemas, upsert targets, foreign-key suspension, statistics, index-build tuning |
| 2 | Other import SQL (`opus_import` outside `importdb`) | mechanical; one search risk (case-insensitive duplicate and mult-value detection) |
| 3 | Web application SQL builder and raw SQL (`opus_app`) | mechanical, with design decisions on join-order and index hints; search risks in regex, JSON first element, `MOD` |
| 4 | Django settings, ORM and models | mechanical; search risk on ORM string lookups |
| 5 | Text semantics: collations, case, accents, padding, sort | **design decision (D3)** and the largest **search risk** |
| 6 | NULL ordering | **search risk** |
| 7 | Numeric and type semantics | design decision (unsigned widening); search risk on `float` range bounds |
| 8 | Error codes, locks, timeouts, sessions | mechanical |
| 9 | Operations and tooling (deploy, CI, packaging, config) | mechanical |
| 10 | Benchmark harness | design decision (what replaces the general-log capture, the owned server and the InnoDB monitors) |
| 11 | Tests | mechanical, but large; the goldens pin MySQL text |
| 12 | Documentation stating MySQL as fact | mechanical |

How MySQL is spread through the tree:

- `git grep -i mysql -- src tests import_tests integration_tests benchmarks scripts docs .github pyproject.toml README.md | wc -l`
  gives 825 lines. The same with `-c ... | wc -l` gives 111 files.
- `opus_log_analyzer` has no MySQL dependence: `git grep -n -i -E "mysql|MySQLdb|innodb" -- src/opus_log_analyzer`
  finds nothing. That kind does not exist there.
- `opus_support` names MySQL collations only in `collation.py` (group 5).

---

## 1. Import database layer

The import talks to the database only through `ImportDBSuper`
(`src/opus_import/importdb/super.py`). The brand classes implement it.
`ImportDBMySQL` (`src/opus_import/importdb/mysql.py`) is the only implementation.
`ImportDBPostgreSQL` (`src/opus_import/importdb/postgresql.py`) is a stub that inherits
every `NotImplementedError`, and `get_db` in `src/opus_import/importdb/__init__.py` has
no PostgreSQL branch (it is commented out).

- **Abstract members a brand must supply:**
  `grep -o "ImportDBSuper::[a-z_]* must be overridden" src/opus_import/importdb/super.py | wc -l`
  gives 52. `grep -c "^    def " src/opus_import/importdb/mysql.py` gives 71 methods in
  the MySQL class.
- **MySQL-specific lines per file in `opus_import`:**

  ```bash
  git grep -cE 'MySQLdb|LOAD DATA|ON DUPLICATE KEY|LAST_INSERT_ID|GET_LOCK|RELEASE_LOCK|IS_USED_LOCK|CONNECTION_ID|SKIP LOCKED|RENAME TABLE|AUTO_INCREMENT|ENGINE=|STATS_SAMPLE_PAGES|INFORMATION_SCHEMA|information_schema|SHOW (VARIABLES|WARNINGS)|@@|innodb_|sql_log_bin|local_infile|wait_timeout|foreign_key_checks|JSON_TABLE|UTC_TIMESTAMP|ALGORITHM=MERGE|IFNULL|<=>' -- src/opus_import
  ```

  This gives `mysql.py` 161, `super.py` 9, `import_processes.py` 5, `table_swap.py` 3,
  `validation_queries.py` 2, `do_recover.py` 2, and 1 each in `do_validate.py`,
  `do_indexes.py` and `do_generation.py`. Outside `mysql.py` the hits are mostly
  docstrings that name the MySQL behavior the code relies on.

The constructs, in the order the class uses them:

### 1.1 Driver, placeholders and cursors — mechanical

- **What and where:**
  - `MySQLdb` (mysqlclient), imported defensively behind `MYSQLDB_AVAILABLE`.
  - `_execute` passes `%s` placeholders, which mysqlclient interpolates on the client.
  - `stream_select` uses `MySQLdb.cursors.SSCursor` with `fetchmany(10000)`.
  - `_check_load` and `update_row` parse `conn.info()` ("Records: … Deleted: … Skipped: …
    Warnings: …", "Rows matched: …").
- **PostgreSQL:**
  - psycopg 3 also uses `%s`.
  - Streaming is a named (server-side) cursor, which lives inside a transaction, or
    `cursor.stream()`.
  - `conn.info()` has no equivalent and none is needed: `cursor.rowcount` after an
    `UPDATE` is already the number of rows matched (PostgreSQL counts rows whose values
    did not change). A `COPY` either loads every row or raises, so the
    skipped-and-warnings check becomes the exception path.

### 1.2 Connecting, the database, and the session — design decision

- **What and where** (`ImportDBMySQL.__init__`, `mysql.py` lines 426–537):
  - `MySQLdb.connect(..., local_infile=...)`, then `USE <db>`.
  - On error 1049 it runs `CREATE DATABASE` with no character set, so the server default
    applies.
  - `SELECT VERSION()`.
  - `set sql_mode = 'NO_ZERO_DATE,NO_ZERO_IN_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION,STRICT_ALL_TABLES'`.
  - `SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED`.
  - `_prepare_import_session` reads `@@GLOBAL.local_infile` and `@@GLOBAL.log_bin`, then
    runs `SET GLOBAL local_infile = ON` and `SET sql_log_bin = 0`.
- **Cross-database statements.** `carry_over_sessions` reads `source.django_session` from
  the previous schema. The benchmark harness, `scripts/import/clone_database.sh` and the
  import suite (`import_tests/tools/build_run.py:936`, `CREATE DATABASE`) all treat a
  MySQL database as a cheap, cross-queryable namespace.
- **PostgreSQL:**
  - A PostgreSQL database cannot be queried from another one, and a connection cannot
    `USE` a different database.
  - The match for a MySQL database is a PostgreSQL *schema* inside one database:
    `CREATE SCHEMA`, `SET search_path`, and `schema.table` across schemas.
  - Strict mode needs nothing: PostgreSQL always rejects out-of-range values and zero
    dates, and raises on division by zero.
  - READ COMMITTED is PostgreSQL's default.
  - There is no binary log to switch off per session. The nearest controls are UNLOGGED
    tables, or `wal_level = minimal` with the table created in the loading transaction.
  - `COPY FROM STDIN` needs no server switch like `local_infile`.
- **Class:** design decision.
  - Option A: one PostgreSQL database per OPUS "database". This loses
    `carry_over_sessions`' cross-database read and the harness's cross-schema copies.
  - Option B: one database holding a schema per OPUS "database". This keeps both, but
    changes what the configuration's `[database] schema_name` names.

### 1.3 Catalog reads — mechanical

- **What and where:**
  - `table_names`: `INFORMATION_SCHEMA.TABLES`, `TABLE_TYPE = 'BASE TABLE'`.
  - `table_info`: `INFORMATION_SCHEMA.COLUMNS` (`DATA_TYPE`, whether `COLUMN_TYPE`
    contains `unsigned`, `CHARACTER_SET_NAME`).
  - `_obs_general_type`: `TABLE_TYPE`.
  - `read_table_keys`: `INFORMATION_SCHEMA.STATISTICS` (`INDEX_NAME = 'PRIMARY'`,
    `NON_UNIQUE`, `INDEX_TYPE`), and `KEY_COLUMN_USAGE` joined to
    `REFERENTIAL_CONSTRAINTS`.
  - `key_space_bytes`: `TABLES.TABLE_ROWS`.
  - `index_space_budget`: `SELECT @@GLOBAL.datadir`.
  - `prune.py`: `information_schema.TABLES` `DATA_LENGTH` and `INDEX_LENGTH` with
    `TABLE_SCHEMA = DATABASE()`.
- **PostgreSQL:**
  - `information_schema.tables` and `information_schema.columns` exist, with lower-case
    names.
  - `STATISTICS` does not exist. Use `pg_index` / `pg_indexes`; a primary key is
    `indisprimary`, not an index named `PRIMARY`.
  - Row estimates come from `pg_class.reltuples`; sizes from `pg_table_size` and
    `pg_indexes_size`.
  - The data directory is `SHOW data_directory`, which needs superuser or
    `pg_read_all_settings`.
  - There is no "unsigned" to read, and a character set is per database, not per column.

### 1.4 DDL — mechanical, with design decisions on index names, statistics and the index-count limit

- **What and where** (`create_table`, `add_keys_statement`, `add_foreign_key_statement`,
  `set_next_id`, `analyze_table`, `create_obs_general_view`):
  - `CREATE TABLE IF NOT EXISTS ... ENGINE=INNODB STATS_SAMPLE_PAGES=500`, with inline
    `DEFAULT`, `AUTO_INCREMENT`, and `CHARACTER SET ascii COLLATE ascii_general_ci` per
    `field_charset`.
  - Key clauses `PRIMARY KEY`, `UNIQUE KEY <name> (...)` and `KEY <name> (...)`, named
    after their first column.
  - `FOREIGN KEY ... ON DELETE x ON UPDATE CASCADE`.
  - Raw `constraint` text.
  - Later keys added by `ALTER TABLE t ADD KEY (...), ADD UNIQUE KEY ...`.
  - `ALTER TABLE ... AUTO_INCREMENT = n`, and `ANALYZE TABLE`.
  - `CREATE OR REPLACE ALGORITHM=MERGE SQL SECURITY INVOKER VIEW obs_general AS SELECT <cols> FROM obs_general_rows [WHERE added <= N AND (removed IS NULL OR removed > N)]`
    (`mysql.py` line 1196).
  - The constant `MYSQL_UNSIZED_KEY_BYTES = 3072` is the InnoDB DYNAMIC-row-format index
    prefix limit.
- **PostgreSQL:**
  - Drop `ENGINE`.
  - `STATS_SAMPLE_PAGES` becomes `ALTER TABLE ... ALTER COLUMN ... SET STATISTICS n`, or
    `default_statistics_target`.
  - `AUTO_INCREMENT` becomes `GENERATED ... AS IDENTITY`. `set_next_id` becomes
    `ALTER TABLE ... ALTER COLUMN id RESTART WITH n` or `setval`.
  - `ANALYZE t`.
  - The view becomes `CREATE OR REPLACE VIEW ... WITH (security_invoker = true)`.
    `security_invoker` is PostgreSQL 15 or later; PostgreSQL views are always inlined, so
    `ALGORITHM=MERGE` has no counterpart. `CREATE OR REPLACE VIEW` accepts the same
    column list.
  - **Index names** are unique per *schema* in PostgreSQL but per *table* in MySQL. Many
    tables have a key named after `opus_id` or `obs_general_id`, so a naming scheme such
    as `<table>__<column>` is needed, and `read_table_keys` must read it back.
  - **Index limit:** PostgreSQL has no 64-indexes-per-table limit, and
    `dev_guide_database_schema.rst` (section "The Use of SQL Indexes") says that limit
    decides which `obs_ring_geometry` columns go unindexed.
  - **Key size:** a btree entry in PostgreSQL is limited to about a third of a page, not
    to a 3072-byte prefix.
  - DDL is transactional in PostgreSQL. That is better for a failed import (nothing half
    created).
- **Class:**
  - Mechanical, except for:
  - a design decision on the per-index statistics target;
  - a design decision on whether to index the columns the 64-index limit leaves out (a
    performance question, not a result question).

### 1.5 Index-build tuning — design decision

- **What and where:** `_prepare_index_session` and `_size_index_sort`:
  - `SHOW VARIABLES WHERE Variable_name IN ('innodb_ddl_buffer_size','innodb_ddl_threads','innodb_buffer_pool_size')`;
  - `SET SESSION innodb_tmpdir`;
  - `SET SESSION innodb_ddl_buffer_size`.
- **PostgreSQL:** `maintenance_work_mem`, `max_parallel_maintenance_workers` and
  `temp_tablespaces`.
- **Class:** design decision. The sizing rule is InnoDB's, and the PostgreSQL knobs divide
  memory differently: one sort per index build, with parallel workers sharing
  `maintenance_work_mem`.

### 1.6 Atomic swap of auxiliary tables — mechanical

- **What and where:**
  - `rename_tables_atomically` issues one multi-table `RENAME TABLE a TO b, c TO d`
    through `_execute_waiting_for_locks`. That reads `@@SESSION.lock_wait_timeout`, sets
    it, retries on 1205, and restores it.
  - `src/opus_import/table_swap.py` swaps the auxiliary tables `param_info`, `partables`
    and `table_names`, and the dictionary tables `contexts` and `definitions`, through
    `__new`, `__old` and `__prev`.
- **Command:** `git grep -n "rename_tables_atomically\|RENAME TABLE" -- src`. Its only
  callers are `table_swap.py` lines 178 and 264.
- **PostgreSQL:**
  - Several `ALTER TABLE ... RENAME TO` statements in one transaction are atomic, and
    `SET LOCAL lock_timeout` bounds the wait.
  - Foreign keys follow a renamed table by OID in both systems, so the module's scheme
    (point the foreign key at `__new` while building) works unchanged.
  - Views also bind to OID in PostgreSQL but by name in MySQL. The one view,
    `obs_general`, reads `obs_general_rows`, which is in no rename set. So this
    difference does not bite today (verified with the command above). It would bite if an
    observation table were ever swapped by rename.

### 1.7 Row writes and upserts — mechanical, with a design decision on conflict targets

- **What and where:**
  - **`bulk_load_rows`:**
    `LOAD DATA LOCAL INFILE %s INTO TABLE t CHARACTER SET utf8mb4 FIELDS TERMINATED BY '\t' ESCAPED BY '\\' LINES TERMINATED BY '\n' (cols)`,
    from a file `load_data_text` writes: `\N` for NULL, backslash escapes, float `repr`,
    booleans as `1`/`0`.
  - **`insert_rows`:** 1000-row multi-value `INSERT`s.
  - **`upsert_row`:** `INSERT ... ON DUPLICATE KEY UPDATE`.
  - **`upsert_rows`:** `INSERT ... VALUES ... AS new ON DUPLICATE KEY UPDATE col = new.col`,
    which needs MySQL 8.0.19.
  - **`insert_rows_keeping_existing`:** `ON DUPLICATE KEY UPDATE k = k`.
  - **`increment_counter`:** `UPDATE t SET col = LAST_INSERT_ID(col + 1) WHERE k = %s`,
    then `SELECT LAST_INSERT_ID()`.
  - **`last_insert_id`:** `SELECT LAST_INSERT_ID()`.
- **PostgreSQL:**
  - `COPY t (cols) FROM STDIN`. Its text format uses the same tab separator, `\N` and
    backslash escapes that `load_data_text` writes.
  - A `bytea` value in that format is written as `\\x<hex>`. The only binary column is
    `user_searches.search_hash`, which the import does not bulk-load (inferred from its
    being a web-application table).
  - `INSERT ... ON CONFLICT (target) DO UPDATE SET col = EXCLUDED.col`, and
    `ON CONFLICT DO NOTHING`.
  - `UPDATE ... RETURNING col`, and `INSERT ... RETURNING id`.
- **Conflict targets:**
  - `ON DUPLICATE KEY` fires on *any* unique key, but `ON CONFLICT DO UPDATE` needs one
    named target.
  - The tables with more than one primary or unique key:
    `git grep -nE "\"(unique|primary_key)\"|\"field_key\": *\"(unique|primary)\"|constraint" -- src/opus_import/table_schemas | awk -F: '{print $1}' | sort | uniq -c | awk '$1>1'`
    gives `cart`, `contexts`, `definitions`, `import_bundle`, `mult_field`, `mult`,
    `search_results` and `user_searches`.
  - The callers of `upsert_rows` (`git grep -nE "upsert_rows?\(" -- src/opus_import | grep -v "def \|importdb/"`)
    both write `mult_group`, whose only key is the primary key `(field_id, grouping)`.
- **Class:** mechanical. The conflict target is a design decision only where a table has
  two unique keys, and no caller upserts into such a table today.

### 1.8 Multi-table writes — mechanical

- **What and where:**
  - `repoint_cart`: `UPDATE cart AS c JOIN obs_general_rows o ... JOIN ... SET ...` and
    `DELETE c FROM cart AS c JOIN ...`.
  - `delete_joined_rows`: `DELETE c FROM t AS c JOIN parent AS p ON ...`.
  - `carry_over_sessions`: `DELETE` and `INSERT ... SELECT ... WHERE expire_date > UTC_TIMESTAMP()`.
- **PostgreSQL:** `UPDATE cart AS c SET ... FROM ... WHERE`, `DELETE FROM t AS c USING
  parent AS p WHERE ...`, and `now() AT TIME ZONE 'UTC'` (see group 7 for datetime
  columns).

### 1.9 JSON — mechanical (PostgreSQL 17) or a rewrite

- **What and where:** `list_junction_mismatches` uses
  `JSON_TABLE(t.col, '$[*]' COLUMNS (v INT PATH '$'))`, anti-joins, `UNION ALL` and
  `COUNT(DISTINCT ...)`.
- **PostgreSQL:** `JSON_TABLE` is in PostgreSQL 17 or later (unverified recollection), or
  `jsonb_array_elements_text(col)::int` in any version.

### 1.10 Named locks and row locks — mechanical

- **What and where:**
  - `named_lock`: `SELECT GET_LOCK(%s, -1)` and `RELEASE_LOCK`.
  - `try_named_lock`: `GET_LOCK(%s, 0)`.
  - `holds_named_lock`: `IS_USED_LOCK(%s) = CONNECTION_ID()`.
  - `named_lock_holder`: `IS_USED_LOCK`.
  - `lock_first_row` and `lock_row`: `... FOR UPDATE SKIP LOCKED`.
  - `set_idle_timeout`: `SET SESSION wait_timeout`.
  - `importdb/__init__.py` `lock_name` hashes to `'opus:' + sha1` to fit MySQL's
    64-character lock-name limit.
  - `src/opus_import/import_processes.py` relies on `CONNECTION_ID` and on
    `LOCK_CONNECTION_IDLE_SECONDS`.
- **PostgreSQL:**
  - `pg_advisory_lock(bigint)`, `pg_try_advisory_lock` and `pg_advisory_unlock`, with the
    key taken from 64 bits of the same hash.
  - The holder comes from `pg_locks` (`locktype = 'advisory'`), compared with
    `pg_backend_pid()`.
  - `FOR UPDATE SKIP LOCKED` is the same.
  - `idle_session_timeout` is PostgreSQL 14 or later.

### 1.11 Foreign-key suspension — design decision

- **What and where:** `add_foreign_keys` brackets work with
  `SET SESSION foreign_key_checks = 0` and `= 1`.
- **PostgreSQL:** has no per-session switch. The options:
  - `ADD CONSTRAINT ... NOT VALID`, then `VALIDATE CONSTRAINT`;
  - `SET session_replication_role = replica`, which needs superuser and also disables
    triggers;
  - add the keys after the data, which the import already does.

### 1.12 Validation SQL — mechanical (import-only)

- **What and where:** `src/opus_import/validation_queries.py`:
  - **Line 301:** `MIN(IFNULL(col, 'NULL'))` and `MAX(...)` over the `obs_wavelength`
    columns. These mix a `double` with a string, so MySQL compares them as strings.
  - **Line 326:** `col <=> %s`.
- **PostgreSQL:** `COALESCE(col::text, 'NULL')`. Without the cast PostgreSQL rejects the
  mixed types. Float-to-text formats differ (PostgreSQL writes `1e-07` where MySQL may
  write `1e-7`), so a string minimum can pick another value. `IS NOT DISTINCT FROM`,
  which a btree index does not serve.
- **Class:** mechanical. The validation output could differ in which value it names as a
  minimum, but not in any search.

---

## 2. Other import SQL

- **Command:**
  `git grep -nE "GROUP BY|HAVING|ORDER BY|LIMIT|DISTINCT|LIKE" -- 'src/opus_import/*.py' ':!src/opus_import/importdb'`
  lists the sites. The ones that matter here:
  - **`steps/do_duplicate_ids.py`:** `GROUP BY opus_id HAVING COUNT(*) > 1`. `opus_id`
    is `ascii_general_ci`, so two IDs that differ only in case are counted as
    duplicates.
  - **`steps/do_import_mult.py`:**
    - Mult values are cached in memory by `opus_support.collation.collation_key`.
    - The unique key `(field_id, value)` on `mult` compares under `utf8mb4_0900_ai_ci`,
      so `Saturn` and `SATURN` are one value.
    - `mult.display` is an `enum('Y','N')`, compared in Python through
      `collation_key(...) == 'y'` (`src/opus_app/apps/tools/import_constants.py`).
  - **`steps/do_validate.py`:** `LIKE %s` at line 100, and `ORDER BY opus_id LIMIT 10` at
    line 690.
  - **`steps/do_import_tables.py`:** line 433 has `ORDER BY id LIMIT %s` with the limit
    as a parameter. PostgreSQL accepts that.
  - **`generations.py`:** line 163 has
    `in_generation_condition = {added} <= %s AND ({removed} IS NULL OR {removed} > %s)`.
    Portable.
  - **`steps/do_django.py`:** drops and recreates `user_searches` and `search_results`,
    then calls `set_next_id`.
- **PostgreSQL:** each statement is portable SQL once quoting changes. What changes is
  what `=` and `GROUP BY` mean on text (group 5).
- **Class:** search risk. **Example:** under a deterministic PostgreSQL collation the
  `mult` unique key `(field_id, value)` admits `Saturn` and `SATURN` as two rows. Then a
  mult widget lists two values, and a search on one misses the other's observations,
  where MySQL stores one value and finds both.

---

## 3. Web application SQL

All raw SQL in the web application is built by `src/opus_app/apps/tools/sql_builder.py`
or written inline in the views.

- **Command (execute sites):** `git grep -cE "\.execute(many)?\(" -- 'src/opus_app/*.py'`
  gives 45 sites. By file: `cart/views.py` 13, `search/views.py` 12, `prune.py` 10,
  `results/views.py` 4, `metadata/views.py` 3, and 1 each in `db_utils.py`,
  `file_utils.py` and `schema_guard.py`.
- **Command (MySQL-only constructs):**

  ```bash
  git grep -cE 'STRAIGHT|MAX_EXECUTION_TIME|IGNORE INDEX|REPLACE INTO|replace_into|RLIKE|REGEXP_LIKE|JSON_EXTRACT|MOD\(|UTC_TIMESTAMP|innodb_lock_wait_timeout|SKIP LOCKED|FOR UPDATE|MYSQL_[A-Z_]+|information_schema|DELETE c FROM|DELETE \{|in_sequence\(|nextset' -- 'src/opus_app/*.py'
  ```

  This gives `sql_builder.py` 23, `search/views.py` 16, `db_utils.py` 7,
  `cart/views.py` 7, `prune.py` 4, and 1 each in `file_utils.py` and `results/views.py`.

### 3.1 Identifier quoting and statement shape — mechanical

- **What:**
  - `sql_builder.quote_identifier` is `connection.ops.quote_name`, so the backtick quoting
    follows the Django backend; under the PostgreSQL backend it produces double quotes.
  - Separators render as `,` with no space, and joins as `a=b`.
  - `LIMIT` and `OFFSET` are rendered as literals.
  - `sort_order_range` uses `BETWEEN`.
  - `row_number` renders `ROW_NUMBER() OVER (ORDER BY ...)`.
  - `insert_into_select` renders `INSERT ... SELECT`.
- **PostgreSQL:** all portable once `quote_name` changes.
  `integration_tests/apps_db_tests/test_search.py` pins the backtick text (group 11).

### 3.2 Parameter expansion — mechanical (needs a driver check)

- **What and where:** `sql_builder.in_sequence` renders `IN %s` and passes a tuple, which
  mysqlclient expands to `(a,b,c)`. Callers: `cart/views.py:1276` and
  `tools/file_utils.py:163`.
- **PostgreSQL:** psycopg 2 expands tuples the same way. psycopg 3 does not, by its
  documentation as recalled (unverified); it wants `= ANY(%s)` with a list. Django's
  psycopg 3 backend uses client-side binding cursors by default (recollection,
  unverified).

### 3.3 Optimizer hints — design decision

- **What and where:**
  - **`STRAIGHT_JOIN`:** `_JOIN_KEYWORDS['STRAIGHT']`. `served_observations_join` renders
    `STRAIGHT_JOIN obs_general ON obs_general.id = <t>.obs_general_id`, used at
    `results/views.py:1427`, `metadata/views.py:387` and `:643`, and in
    `tools/file_utils.py`.
  - **`IGNORE INDEX FOR GROUP BY (PRIMARY)`:** `AliasedTable(..., ignore_for_group_by=...)`,
    at `metadata/views.py:360` (mult counts).
  - **`/*+ MAX_EXECUTION_TIME(n) */`:** `Select(max_execution_time=...)`, used by
    `api_string_search_choices` with `STRINGCHOICE_FULL_SEARCH_TIME_THRESHOLD = 500`.
- **PostgreSQL:**
  - There are no per-statement join-order or index hints without the `pg_hint_plan`
    extension. `SET LOCAL join_collapse_limit = 1` makes the planner keep the written
    join order.
  - `MAX_EXECUTION_TIME` becomes `SET LOCAL statement_timeout` inside a transaction. The
    error is SQLSTATE 57014 rather than MySQL error 3024, and the code's fallback to the
    full search must test for it.
- **Class:** design decision between `pg_hint_plan`, a session setting, or dropping the
  hints. All of them affect plans and timings, not results.

### 3.4 `REPLACE INTO`, multi-table `DELETE`, `DELETE ... LIMIT` — mechanical

- **What and where:**
  - `sql_builder.replace_into_values` and `replace_into_select` render `REPLACE INTO`.
    The cart calls them at `cart/views.py` lines 1222 and 1264 (with `executemany`), 1575
    and 1711.
  - `sql_builder.delete_joined` renders `DELETE t FROM ...`, at `cart/views.py:1604`.
  - `prune.py` uses `DELETE c FROM cart AS c LEFT JOIN django_session AS s ... WHERE s.session_key IS NULL`
    and `DELETE FROM search_results WHERE search_id = %s LIMIT %s`.
- **PostgreSQL:**
  - `INSERT ... ON CONFLICT (session_id, obs_general_id) DO UPDATE`. `cart` has the
    unique constraint `all_fields (session_id, obs_general_id)` and an auto-increment
    `id`.
  - `REPLACE` deletes and reinserts, so it gives the row a new `id`; `ON CONFLICT`
    keeps it.
  - No web-application code orders or reads by `cart.id`:
    `git grep -nE "column\('id', *(CART|'cart')|cart\.id|order_by\('id'|'-id'" -- 'src/opus_app/*.py'`
    finds nothing.
  - `DELETE ... USING`, or `NOT EXISTS`.
  - `DELETE ... WHERE ctid IN (SELECT ctid ... LIMIT n)`.

### 3.5 `GROUP BY` with a non-aggregated column — mechanical

- **What and where:**
  - `cart/views.py` `_get_download_info` (around lines 1018–1096) groups by the aliases
    `cat`, `sort`, `short`, `ver`, `full` and `checked`.
  - It selects `t2.download_size` without aggregating it, through a comma join with a
    derived table `t2` grouped by `(short_name, version_name)`.
  - The `WHERE` clause equates `t2`'s two columns with `obs_files`', and both are in the
    outer `GROUP BY`. So `download_size` is determined by the group.
  - MySQL accepts the statement. Nothing in the tree sets `sql_mode` for the web
    application: `grep -rn -i "sql_mode\|sql-mode" benchmarks/scenarios/my.cnf.template src/opus_deploy`
    finds nothing. Whether MySQL accepts it by its functional-dependency inference under
    `ONLY_FULL_GROUP_BY` or because a server drops that mode was not determined.
- **PostgreSQL:** infers functional dependence only from a grouped primary key, so it
  rejects the column. The rewrite is `any_value(t2.download_size)` (PostgreSQL 16 or
  later), `MAX(...)`, or adding it to the `GROUP BY`. Each gives the same value, since
  there is one per group.
- **Class:** mechanical.

### 3.6 Regular expressions — search risk

- **What and where:**
  - `search/views.py` `get_string_query` (lines 1820–1918) renders the `regex` query
    type as `RLIKE` (`_BINARY_OPERATORS`).
  - `_server_accepts_regex` (line 1795) asks the server to validate a pattern with
    `SELECT REGEXP_LIKE("x", %s)`.
  - The help page promises ICU syntax: `src/opus_app/apps/help/templates/help/gettingstarted.html:79`
    links the ICU regular-expression guide. `docs/dev_guide_webapp_search.rst:77` says
    the Python `regex` module is used because it is close to ICU.
- **PostgreSQL:**
  - `~` and `~*` use Spencer's Advanced Regular Expressions, not ICU.
  - In ARE, `\b` is a backspace; word boundaries are `\y`, `\m` and `\M`.
  - ARE has no possessive quantifiers and no `\p{...}` Unicode properties.
  - Case-insensitivity must be asked for with `~*`. MySQL `RLIKE` is case-insensitive
    under a `_ci` column collation.
  - Regular expressions are not supported on columns with a nondeterministic collation.
  - `"x"` is an identifier in PostgreSQL, so the validation probe fails as written.
- **Class:** search risk. **Example:** a `regex` search for `\bS\b` (the letter S as a
  word) matches through ICU in MySQL but searches for backspace-S-backspace under
  PostgreSQL's `~*`. The capture holds no regular expression (`cap '\b(RLIKE|REGEXP)\b'`
  gives 0).

### 3.7 First element of a JSON list — search risk

- **What and where:** `sql_builder.json_extract_first` renders `JSON_EXTRACT(expr, "$[0]")`
  (a double-quoted literal). `add_mult_table_joins` uses it to join and sort a
  MULTIGROUP field by the first id of a `mult_list` column (`obs_general.target_name`,
  `obs_general.target_class`).
- **PostgreSQL:** `(expr->>0)::integer` on `jsonb`. The double-quoted path is an
  identifier there.
- **Class:** search risk. **Example:** sorting results by Intended Target Name joins
  `mult` on `JSON_EXTRACT(obs_general.target_name, "$[0]")`. In MySQL a JSON integer
  compares equal to the integer column. In PostgreSQL the comparison type is chosen by
  the rewrite, and a wrong cast (text rather than integer) sorts `10` before `9`. Not in
  the capture: `cap 'JSON_EXTRACT'` gives 0.

### 3.8 Longitude arithmetic — search risk

- **What and where:** `sql_builder.angular_separation` (line 246) renders
  `ABS(MOD(%s - col + 540., 360.) - 180.)` for longitude searches (`get_longitude_query`).
- **PostgreSQL:**
  - There is no `mod(double precision, double precision)`.
  - Casting to `numeric` changes rounding.
  - `x - 360 * floor(x / 360)` in `double precision` matches MySQL's `fmod` while
    `x >= 0`, which holds when both longitudes lie in `[0, 360]`.
- **Class:** search risk. **Example:** a longitude search centred on 0 with a half-width
  of 10 compares `angular_separation(...) <= 10`. A `numeric` rewrite can move an
  observation whose separation is 10 in binary floating point across the bound. Not in
  the capture: `cap 'MOD\('` gives 0.

### 3.9 Search-build transaction — mechanical

- **What and where:** `search/views.py` `_build_search_results` (lines 1104–1206):
  - reads `SELECT @@SESSION.innodb_lock_wait_timeout` (line 1157);
  - sets `SET SESSION innodb_lock_wait_timeout = SEARCH_BUILD_TIMEOUT`;
  - inside `transaction.atomic()`, runs `SELECT ... FROM user_searches WHERE id = %s FOR UPDATE`
    and
    `INSERT INTO search_results (search_id, sort_order, obs_general_id) SELECT <id>, ROW_NUMBER() OVER (ORDER BY ...), obs_general.id ...`;
  - then `UPDATE user_searches SET result_count = %s, results_built_at = UTC_TIMESTAMP(), last_used_at = UTC_TIMESTAMP()`;
  - restores the wait timeout afterwards.
  - `_stamp_last_used` uses `FOR UPDATE SKIP LOCKED` and `UTC_TIMESTAMP()`.
  - `_save_registration` retries once on a deadlock.
- **PostgreSQL:**
  - `SET LOCAL lock_timeout` inside the atomic block, with no read and restore.
  - `now() AT TIME ZONE 'UTC'`, which is the transaction's start time rather than the
    statement's (see group 7).
  - `cursor.rowcount` after `INSERT ... SELECT` works the same way.

### 3.10 String-choice autocomplete — mechanical

- **What and where:** `api_string_search_choices` (around `search/views.py` lines 270–370):
  - `SELECT /*+ MAX_EXECUTION_TIME(500) */ DISTINCT col ... ORDER BY col LIMIT n+1`;
  - it catches `DatabaseError` when `e.args[0] != MYSQL_EXECUTION_TIME_EXCEEDED`;
  - it calls `cursor.nextset()`.
- **PostgreSQL:**
  - `SET LOCAL statement_timeout`.
  - The error is identified by `e.__cause__.sqlstate == '57014'`.
  - psycopg 3 has `nextset()`.

---

## 4. Django settings, ORM and models

### 4.1 Settings — mechanical

- **What and where:** `src/opus_app/settings.py`:
  - `_db_engines` maps the brand to `django.db.backends.mysql` and has a PostgreSQL
    entry.
  - `DATABASES` sets no `OPTIONS` and no `init_command`. Django's MySQL backend sets
    READ COMMITTED itself; the capture shows one
    `SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED` (`cap 'SET SESSION TRANSACTION'`
    gives 1).
  - Caches are memcached or local memory, so there is no database cache table.
  - `DEFAULT_AUTO_FIELD = AutoField`.
  - `TIME_ZONE = 'America/Los_Angeles'` (line 156) and `USE_TZ = True` (line 168).
- **PostgreSQL:** `django.db.backends.postgresql` with `psycopg`. `pyproject.toml` has
  `mysqlclient` and `types-mysqlclient`, and no psycopg
  (`grep -n -i "mysqlclient\|psycopg" pyproject.toml`).

### 4.2 Models — mechanical

- **What and where:**
  - The models are generated by inspectdb (`scripts/models/create_opus_models.sh`).
  - They are unmanaged: `git grep -c "managed = False" -- src/opus_app` gives
    `search/models.py` 47, `tools/dictionary.py` 3 and `cart/models.py` 1.
  - There are no migrations: `find src -type d -name migrations | wc -l` gives 0.
  - ASCII columns carry `db_collation='ascii_general_ci'`:
    `git grep -c "db_collation='ascii_general_ci'" -- 'src/opus_app/*.py'` gives
    `search/models.py` 21 and `cart/models.py` 2. These are every `db_collation` in the
    app (the same count without the value).
  - `tools/db_utils.is_ascii_column` reads that attribute to decide whether to fold a
    caller's text.
  - `JSONField` covers `target_name`, `target_class`, `preview_images` and `ranges`;
    `BinaryField` covers `search_hash` (`search/models.py` lines 251, 252, 632, 954, 988).
- **PostgreSQL:**
  - The models are regenerated by inspectdb against the PostgreSQL schema.
  - `is_ascii_column` needs a new marker; a PostgreSQL collation name would carry none of
    the meaning.
  - A `jsonb` column comes back from a raw cursor already decoded by psycopg, so the raw
    `json.loads` calls on JSON columns fail on a `dict`. Those calls are in
    `results/views.py` lines 163 and 1907, and `paraminfo/models.py:303`
    (`git grep -n "json.loads" -- src/opus_app`).

### 4.3 ORM string lookups — search risk

- **What and where:**
  - `search/views.py` `get_param_info_by_slug`:
    `ParamInfo.objects.get(slug=...)`, and `old_slug`.
  - `results/views.py` lines 628–629:
    `TableNames.objects.filter(label__in=..., display='Y')`.
  - `tools/db_utils.query_table_for_opus_id` and `targets_for_opus_id` use
    `ascii_comparable` with the ORM.
  - In the capture (`\x60` is a backtick and `\x27` a quote, in Python's regular
    expressions):
    - `cap '\x60(slug|old_slug)\x60 = \x27'` gives 31;
    - `cap '\x60(category_name|name)\x60 = \x27'` gives 74;
    - `cap '\x60session_key\x60 = \x27'` gives 90.
- **PostgreSQL:** the ORM's `=` takes the column's collation. Under a deterministic
  collation it is case-sensitive.
- **Class:** search risk. **Example:** `get_param_info_by_slug` (from `search/views.py`
  line 1407) passes the slug to `ParamInfo.objects.get(slug=slug)` and
  `get(old_slug=slug)` as given, lowering only a unit suffix. The capture holds
  `param_info.slug = 'opusid'`. Under `utf8mb4_0900_ai_ci` a caller who writes `OPUSID`
  finds that row. Under a deterministic PostgreSQL collation the lookup misses, and the
  request fails as an unknown slug.

---

## 5. Text semantics (D3)

### 5.1 The exact collations

- **Schema default** (`docs/dev_guide_database_schema.rst` lines 419–433, section "String
  Columns and Character Sets"):
  - Strings take the schema's character set `utf8mb4` with collation
    `utf8mb4_0900_ai_ci`: UCA 9.0.0, accent- and case-insensitive, NO PAD.
  - The code names no character set on `CREATE DATABASE` or `CREATE TABLE`
    (`MYSQL_CHARSET_SQL` in `mysql.py` has only `ascii`), so this is MySQL 8's server
    default.
  - `benchmarks/scenarios/my.cnf.template` sets no character set or collation:
    `grep -n -i "character\|collation" benchmarks/scenarios/my.cnf.template` finds
    nothing.
  - **Needs a live schema to confirm** on the production server.
- **ASCII columns:** `"field_charset": "ascii"` becomes
  `CHARACTER SET ascii COLLATE ascii_general_ci`: case-insensitive, PAD SPACE, sorting by
  byte with letters folded to upper case.
  - `grep -l '"field_charset": "ascii"' src/opus_import/table_schemas/*.json | wc -l`
    gives 10 schema files. Summing `grep -c` over them gives 22 columns.
  - `ls src/opus_import/table_schemas/*.json | wc -l` gives 42 schema files in all.
- **Python mirrors** (`src/opus_support/collation.py`):
  - `ASCII_COLLATION = 'ascii_general_ci'` and `UNSTORED_ASCII_CHARACTER = '\x7f'`.
  - `collation_key` (NFKD, combining marks dropped, then casefold) approximates
    `utf8mb4_0900_ai_ci`.
  - `sql_builder.ascii_comparable` folds a caller's text to ASCII before it meets an
    ASCII column. NFKD, or NFD for `regex`; anything else becomes DEL.
  - `ascii_collation_key` is the folded text, right-stripped of spaces and lower-cased.
  - Results, files and import constants are keyed by these in memory:
    `results/views.py` lines 612–630, `tools/file_utils.py`, `tools/import_constants.py`.

### 5.2 The string-search columns and their collations

The STRING-searchable columns are listed by this command:

```bash
python3 -I -c 'import json,glob; [print(f.split("/")[-1], c["field_name"], c.get("field_type"), c.get("field_charset","(schema default)")) for f in sorted(glob.glob("src/opus_import/table_schemas/*.json")) for c in json.load(open(f)) if isinstance(c,dict) and str(c.get("pi_form_type","")).startswith("STRING")]'
```

It gives 18 columns. Sixteen are ASCII; two take the schema default
(`obs_mission_hubble.hst_pi_name` and `obs_pds.note`).

### 5.3 What the code relies on

| Reliance | Where | Example |
|---|---|---|
| Case-insensitive `=` on ASCII identifiers | URL OPUS IDs, `obs_general.opus_id = 'co-iss-w1477654052'` in the capture; `query_table_for_opus_id` | `CO-ISS-W1477654052` finds the same observation |
| Accent folding before an ASCII column | `ascii_comparable` | `VGÍSS_6210` finds `VGISS_6210` (pinned by `integration_tests/test_api/test_ascii_columns_api.py`) |
| Case- and accent-insensitive `=` on utf8mb4 | `ParamInfo` slug, category and name lookups; `mult` unique key `(field_id, value)`; `mult_group` key `(field_id, grouping)` | `slug = 'OPUSID'` finds `opusid` |
| Case-insensitive `LIKE` | `get_string_query`: contains, begins, ends, excludes | capture: `bundle_id LIKE '%co%'` finds `COISS_2001` |
| Accent-insensitive `LIKE` on utf8mb4 | `obs_pds.note`, `obs_mission_hubble.hst_pi_name` | `contains muller` finds a stored `Müller` (inferred from the collation, not run) |
| Case-insensitive `GROUP BY` and duplicate detection | `do_duplicate_ids.py` | two OPUS IDs differing in case are one group |
| Trailing spaces ignored on ASCII | every ASCII `=` | `'COISS_2001 ' = 'COISS_2001'` is true |
| ASCII sort with letters folded upward | `ORDER BY obs_pds.bundle_id` (capture, 2 statements); `ORDER BY obs_files.opus_id, ...` (capture, 4) | `VGISS_6210` sorts before `VG_2810` |
| UCA sort, punctuation first | `ORDER BY param_info.category_name, sub_heading, disp_order` (capture, 56) | `obs_surface_geometry__saturn` sorts before `obs_surface_geometry_name` |

The capture counts come from these commands:

- `cap 'ORDER BY \x60obs_pds\x60\.\x60bundle_id\x60'` gives 2;
- `cap 'ORDER BY \x60obs_files\x60'` gives 4;
- `grep -oE "ORDER BY [^;]*" benchmarks/scenarios/queries.sql | sed -E 's/LIMIT [0-9]+//; s/ BETWEEN.*//' | sort | uniq -c | sort -rn`
  lists the distinct `ORDER BY` clauses, the `category_name` one 56 times.

Input is stripped before it reaches the query (`search/views.py` lines 717 and 770,
`.strip()`). So the trailing-space reliance is about stored values, and whether any
stored value ends in a space needs live data.

### 5.4 String predicate kinds

In the code, `get_string_query` maps each query type to a predicate:

| Query type | Predicate |
|---|---|
| contains | `LIKE '%v%'` |
| begins | `LIKE 'v%'` |
| ends | `LIKE '%v'` |
| matches | `=` |
| excludes | `NOT LIKE '%v%'` |
| regex | `RLIKE` |

Backslash is escaped for every type except `regex`, and `%` and `_` for every type except
`matches`. Several values are ORed.

In the capture:

| Predicate | Count | Command |
|---|---|---|
| `LIKE` (contains), all on `obs_pds.bundle_id` | 2 statements | `cap '\bLIKE\b'`, `cap '\x60bundle_id\x60 LIKE'` |
| `=` against a string literal | 229 statements | `cap '= \x27[^\x27]*\x27'` |
| `NOT LIKE`, `RLIKE`/`REGEXP` | none | |

The 229 `=` statements include ORM equality on `param_info` `slug`, `category_name` and
`name`, `django_session.session_key`, `obs_general.opus_id` and `obs_files.short_name`.

### 5.5 PostgreSQL options (D3)

- **(a) ICU nondeterministic collations.** For example
  `CREATE COLLATION opus_ci_ai (provider = icu, locale = 'und-u-ks-level1', deterministic = false)`.
  - `=`, `GROUP BY`, `DISTINCT`, unique indexes and `ORDER BY` become case- and
    accent-insensitive.
  - Better: one declaration per column, and the queries are unchanged.
  - Worse:
    - Comparisons are slower.
    - Btree deduplication is off for such columns.
    - Regular expressions are refused on them.
    - `LIKE` on them is allowed only from PostgreSQL 18 (unverified recollection).
    - ICU's root order is close to, but not guaranteed identical to, MySQL's UCA 9.0.0
      `0900` weights.
    - Nothing in ICU reproduces `ascii_general_ci`'s "upper-case then compare bytes"
      order or its PAD SPACE.
- **(b) `citext`.**
  - Case-insensitive only, through `lower()`, with no accent folding.
  - It sorts by `lower(value)` under the database collation. Under `C`, `_` (0x5F) sorts
    *before* the lower-case letters, the opposite of `ascii_general_ci`, which folds to
    upper case so `_` sorts after `Z`.
  - `LIKE` and `~` work (`citext` makes them case-insensitive).
- **(c) Deterministic `C` (or ICU) columns plus rewritten predicates and expression
  indexes:**
  - `upper(rtrim(col))` for `=`;
  - `ILIKE` for the `LIKE` family;
  - `upper(col) COLLATE "C"` for `ORDER BY` on ASCII columns, which reproduces
    `ascii_general_ci` exactly for ASCII text;
  - `unaccent` (an extension; it needs an immutable wrapper to be indexed) for the
    utf8mb4 columns.
  - Better: exact control.
  - Worse: every predicate site and every index changes, and the ORM lookups need
    `Upper()` or `__iexact`.
- **Class:** design decision (D3) and search risk.
- **Example for sort order:** the docs' pair `VGISS_6210` and `VG_2810`.
  - MySQL `ascii_general_ci` puts `VGISS_6210` first.
  - ICU root (punctuation first) puts `VG_2810` first.
  - `C` on these upper-case values puts `VGISS_6210` first.
  - `citext` under `C` compares `vgiss_6210` with `vg_2810` and puts `VG_2810` first.

---

## 6. NULL ordering — search risk

- **What and where:**
  - MySQL sorts NULL first in `ASC` and last in `DESC`; PostgreSQL does the opposite.
  - The default sort is `time1,opusid` (`DEFAULT_SORT_ORDER` in `search/views.py`), with
    `opusid` always appended (`FINAL_SORT_ORDER`).
  - `obs_general.time1` is nullable: `cols obs_general | grep -E "^(time1|time2|opus_id) "`
    gives `time1 real8 NULL`.
  - Every search build numbers rows with `ROW_NUMBER() OVER (ORDER BY obs_general.time1 ASC|DESC, obs_general.opus_id ASC)`.
  - `selector_label` sorts by a scalar subquery `MIN(mult.label)`, which is NULL when
    there is no label.
  - Cart order uses `row_number` (around `cart/views.py:1370`).
- **Command (capture):**
  - `cap 'ORDER BY \x60obs_general\x60\.\x60time1\x60'` gives 22 search builds.
  - `cap 'ORDER BY [^)]*\x60opus_id\x60'` gives 26.
  - Among the `obs_*` columns that carry a `pi_form_type`, 302 in all, 232 are nullable:

    ```bash
    python3 -I -c 'import json,glob; cs=[c for f in glob.glob("src/opus_import/table_schemas/obs_*.json") for c in json.load(open(f)) if isinstance(c,dict) and c.get("pi_form_type")]; print(len(cs), sum(1 for c in cs if not c.get("field_notnull")))'
    ```

    Each of these can be a sort column.
- **PostgreSQL:** explicit `NULLS FIRST` on `ASC` and `NULLS LAST` on `DESC` everywhere
  `ORDER BY` is rendered. An index serves `ORDER BY time1 NULLS FIRST` only if it is
  declared that way, or scanned backward for the mirror order.
- **Class:** search risk.
- **Example:** the capture's 22 search builds. An observation with no `time1` gets
  `sort_order` 1 under MySQL `ASC` and the last position under PostgreSQL. Page 1 of
  every default-sorted search changes.
- **Second example from the capture:** `ORDER BY param_info.category_name ASC, param_info.sub_heading ASC, param_info.disp_order ASC`
  (56 statements). `sub_heading` is nullable (`cols param_info`), so parameters with no
  sub-heading move from the head of their category to its tail.

---

## 7. Numeric and type semantics

### 7.1 Unsigned and narrow integers — design decision

- **Type counts:**

  ```bash
  grep -ohE '"field_type": *"[^"]+"' src/opus_import/table_schemas/*.json | sed -E 's/.*"([^"]+)"$/\1/; s/^varchar[0-9]+$/varcharN/' | sort | uniq -c | sort -rn
  ```

  | field_type | count | field_type | count |
  |---|---|---|---|
  | real8 | 219 | text | 5 |
  | mult_idx | 72 | enum | 5 |
  | varcharN | 68 | int1 | 4 |
  | uint4 | 60 | int2 | 3 |
  | uint2 | 13 | uint8 | 2 |
  | int4 | 13 | uint1 | 2 |
  | flag_yesno | 9 | real4 | 2 |
  | flag_onoff | 8 | mult_list | 2 |
  | datetime | 7 | json | 2 |
  | binary32 | 1 | | |

  There is no `int3`.
- **The MySQL map** is `MYSQL_FIELD_TYPE_SQL` in `mysql.py` (line 77).
  - **`mult_idx`, `flag_yesno`, `flag_onoff`:** `smallint unsigned`.
  - **`uint4`:** `int unsigned`. All `id` and `obs_general_id` columns are this type.
- **PostgreSQL** has no unsigned types.

  | MySQL type | PostgreSQL type | Note |
  |---|---|---|
  | `smallint unsigned` (0–65535) | `integer` | or `smallint` if values stay below 32768 |
  | `int unsigned` | `bigint` | or `integer` if ids stay below 2^31 |
  | `bigint unsigned` | `numeric(20)` | or `bigint` if values stay below 2^63 |
  | `tinyint` and `tinyint unsigned` | `smallint` | |
  | `float` | `real` | |
  | `double` | `double precision` | |

- **Class:** design decision. Widening `uint4` to `bigint` doubles the width of every id,
  foreign key and junction-table column and their indexes. Keeping `integer` needs the
  live maxima, which need a live schema to confirm.

### 7.2 `real4` range bounds — search risk (inferred, unverified)

- **What and where:** the two `real4` columns are `obs_wavelength.wavelength1` and
  `wavelength2`:

  ```bash
  grep -B3 '"real4"' src/opus_import/table_schemas/*.json | grep field_name
  ```

  The range query compares them with `>=` and `<=` against a literal, which the capture
  writes as `0.5e0`.
- **PostgreSQL:** a literal with a decimal point or exponent is typed `numeric`, not
  `double precision`. How `real <= numeric` resolves was not checked. If it resolves to
  `real`, the bound is rounded to single precision first. MySQL compares in double.
- **Example:** with a stored `wavelength1` of `0.1` (single precision is about
  `0.10000000149`), `wavelength1 <= 0.1` is false in MySQL. It is true if PostgreSQL
  compares in `real`. A translator or the builder should cast the bound to
  `double precision`.

### 7.3 Float literals and division — mechanical

- `cap '\d\.\d+e0|\de0\b'` gives 14 statements with `e0` literals. Compared with a
  `double precision` column they resolve to `double precision`, as in MySQL.
- `540.` and `360.` (in `angular_separation`) are valid `numeric` literals.
- No integer division appears in the capture (`grep -c " / " benchmarks/scenarios/queries.sql`
  gives 0).

### 7.4 Enums — search risk

- **What and where** (`cols` per table):
  - `mult.display` `enum('Y','N')`;
  - `import_bundle.state`;
  - `import_process.state`;
  - `schema_version.state` and `schema_version.pending_state`.
- **MySQL** compares an enum as a string under the column collation, so `'y' = 'Y'`, and
  stores an inserted `'y'` as `'Y'` (recollection, unverified).
- **PostgreSQL** enum types reject a label not in the type, and compare case-sensitively.
  A `varchar` with a `CHECK` behaves like any text column.
- **Class:** search risk. **Example:** the mult widget filters `display='Y'`
  (`ui/views.py` lines 635, 649 and 680; `search/forms.py:157`). The import writes the
  instrument module's `disp` value (`do_import_mult.py:517`). If any module writes `'y'`,
  MySQL stores and finds `'Y'`, but PostgreSQL rejects the row (enum) or hides the value
  from the widget (text). Whether any module writes lower case was not traced.
  `table_names.display` is `varchar1`, not an enum (`cols table_names`).

### 7.5 Datetime and time zones — design decision (unverified)

- **What and where:**
  - The 7 `datetime` columns: `django_session.expire_date`, `import_bundle.started_at`
    and `finished_at`, `import_process.started_at` and `progress_at`,
    `user_searches.results_built_at` and `last_used_at`.
  - `USE_TZ = True`.
  - `UTC_TIMESTAMP()` writes naive UTC.
  - The capture holds 91 statements with a datetime literal
    (`cap '\x27\d{4}-\d\d-\d\d \d\d:\d\d:\d\d'`).
- **PostgreSQL:**
  - `timestamp with time zone` is what Django's PostgreSQL backend expects for an aware
    `DateTimeField`.
  - `timestamp without time zone` returns naive values that Django then treats according
    to its own rules (not checked).
  - `now()` is the transaction's start time; MySQL's `UTC_TIMESTAMP()` is the statement's.
- **Class:** design decision between `timestamptz` and `timestamp`. No search reads these
  columns.

### 7.6 JSON and binary — design decision

- **What and where:**
  - `JSON` columns: `obs_preview.preview_images`, `param_info.ranges`, and the two
    `mult_list` columns.
  - `binary(32)`: `user_searches.search_hash`, a SHA-256 value, exactly 32 bytes.
- **PostgreSQL:**
  - `jsonb` or `json`. Both MySQL `JSON` and `jsonb` reorder object keys; whether into
    the same order was not checked, and that order reaches API output through
    `preview_images`.
  - `bytea`.

---

## 8. Error codes, locks, timeouts — mechanical

- **What and where:**
  - **Import** (`mysql.py`):
    - `ERR_UNKNOWN_DATABASE = 1049`;
    - `ERR_LOCK_WAIT_TIMEOUT = 1205`;
    - `ERR_DEADLOCK = 1213`;
    - `ERR_DUPLICATE_KEY = 1062`;
    - `ERRS_LOCAL_INFILE_REFUSED = {1148, 2068, 3948}`.
  - **Web** (`tools/db_utils.py`):
    - `MYSQL_TABLE_NOT_EXISTS = 1146`, caught by `unserved_observations_exist`;
    - `MYSQL_EXECUTION_TIME_EXCEEDED = 3024`;
    - `MYSQL_LOCK_WAIT_TIMEOUT = 1205`;
    - `MYSQL_DEADLOCK = 1213`.
    - `is_lock_timeout_error` and `is_deadlock_error` read `exc.args[0]`.
  - `schema_guard.py` reads `schema_version` and catches `DatabaseError`. It is portable.
  - **Command:** `git grep -nE "MYSQL_[A-Z_]+ *=|ERR_[A-Z_]+ *=|ERRS_[A-Z_]+ *=" -- src`.
- **PostgreSQL:** SQLSTATE, read from `exc.__cause__.sqlstate` behind Django's wrapper.

  | MySQL error | SQLSTATE | Meaning |
  |---|---|---|
  | 1205 | 55P03 | `lock_not_available`, from `lock_timeout` |
  | 1213 | 40P01 | deadlock |
  | 1062 | 23505 | unique violation |
  | 1146 | 42P01 | undefined table |
  | 3024 | 57014 | `query_canceled`, from `statement_timeout` |
  | 1049 | 3D000 | invalid catalog name |
  | local-infile refusals | (none) | none apply to `COPY FROM STDIN` |

  In PostgreSQL an error inside a transaction aborts the transaction until rollback. So a
  caught 1146 inside `atomic()` needs a savepoint where MySQL needs none.

---

## 9. Operations and tooling — mechanical

- **What and where:**
  - **`src/opus_deploy/server/database/dump_db.sh`:** `mysqldump --single-transaction`.
  - **`src/opus_deploy/server/database/load_db.sh`:** `CREATE DATABASE` piped to `mysql`;
    `sed` strips `/*!50013 DEFINER=`.
  - **`scripts/import/clone_database.sh`:** `mysqldump` piped to `mysql`, with DEFINER
    stripped.
  - **`_write_opus_toml.sh` line 162:** `brand = "MySQL"`.
  - **`deploy.env.template`:** the MySQL server and user.
  - **`.github/workflows/run-tests.yml`:** a `mysql:8.0` service and
    `default-libmysqlclient-dev`.
  - **`pyproject.toml`:** `mysqlclient` and `types-mysqlclient`.
  - **`src/opus_config/config.py`:**
    - `DATABASE_BRANDS = ('MySQL', 'PostgreSQL')`;
    - the `search_build_timeout` docstring names `innodb_lock_wait_timeout`;
    - `server_tmpdir` names `mysqld`.
  - **`docs/user_guide_installation.rst` line 86:** requires "MySQL 8.0.19 or later".
- **Command:**
  `git grep -l -i -E "mysql|mysqldump" -- src/opus_deploy scripts .github pyproject.toml src/opus_config`.
- **PostgreSQL:**
  - `pg_dump` / `pg_restore`. `-n` selects a schema, under option B of 1.2.
  - `CREATE DATABASE ... TEMPLATE`, or `pg_dump | psql`.
  - A `postgres` service in CI.
  - `psycopg[binary]`.
  - There are no DEFINER clauses to strip.

---

## 10. Benchmark harness — design decision

- **What and where:**
  - **`benchmarks/bench_server.py`:**
    - owns a `mysqld` from a tarball (`benchmarks/scenarios/server.toml` names
      `mysql-8.0.46-linux-glibc2.28-x86_64`) and `my.cnf.template`;
    - sizes the buffer pool and redo log by `innodb_dedicated_server`'s rule;
    - reads `SHOW GLOBAL STATUS`, `@@GLOBAL.max_connections` and
      `performance_schema.global_variables`;
    - connects with `charset='utf8mb4'`.
  - **`benchmarks/monitor.py`:** checkpoint age from `Innodb_redo_log_current_lsn` and
    `Innodb_redo_log_checkpoint_lsn`.
  - **`benchmarks/bench_db.py`:** reads `information_schema` (`TABLES`, `STATISTICS`,
    `INNODB_TABLESPACES`), `sys.schema_unused_indexes`,
    `performance_schema.table_io_waits_summary_by_index_usage`, and
    `@@innodb_buffer_pool_size`; sets `information_schema_stats_expiry = 0`.
  - **`benchmarks/schema_copy.py`:** copies by `SHOW CREATE TABLE` and `SHOW CREATE VIEW`,
    handles FULLTEXT and SPATIAL key lines, and reads
    `information_schema.VIEW_TABLE_USAGE`.
  - **`benchmarks/query_capture.py`:** writes the capture from the general log
    (`log_output = TABLE`, `TRUNCATE mysql.general_log`, `SET GLOBAL general_log`). Its
    `classify()` sorts statements into skip, execute, read, write_select,
    create_temporary_select, write and record.
  - **`benchmarks/option_prototypes.py`:** `ENGINE=InnoDB`, `mysql.innodb_index_stats`,
    `@@innodb_page_size`, `SET GLOBAL innodb_fast_shutdown`.
  - **`benchmarks/resort_probe.py` and `option_probe.py`:** `EXPLAIN ANALYZE`.
  - **`benchmarks/side_probe.py`:** reads the isolation level.
  - **`benchmarks/bench_web.py`:** an `O_DIRECT` cold restart.
  - **`benchmarks/compare.py`:** refuses result files of differing brands (lines 159 and
    823–827).
- **Command:**
  `grep -nE "SHOW|performance_schema|sys\.|innodb_|Innodb_|@@|information_schema|EXPLAIN|general_log|mysqld|mysqladmin" benchmarks/*.py`.
- **PostgreSQL:**
  - An owned `postgres` from a build (S1), with `postgresql.conf` sized by its own rules.
  - `pg_stat_wal` and `pg_stat_checkpointer` for write pressure.
  - `pg_total_relation_size`.
  - `pg_stat_user_indexes.idx_scan` for unused indexes; `pg_statio_user_indexes` for
    index I/O.
  - `pg_dump --schema-only` for a copy.
  - `log_statement = 'all'` or `auto_explain` for a capture. `pg_stat_statements`
    normalizes literals away, so it cannot replay.
- **Class:** design decision, among others:
  - whether `compare.py` compares across brands at all;
  - whether the capture is replayed through a translator (S5) or re-captured from a
    PostgreSQL-backed web server.

---

## 11. Tests — mechanical, large

- **Command:**

  ```bash
  git grep -cE "STRAIGHT_JOIN|RLIKE|REGEXP|REPLACE INTO|MAX_EXECUTION_TIME|ON DUPLICATE KEY|LOAD DATA|GET_LOCK|ENGINE=|innodb_|IGNORE INDEX|LAST_INSERT_ID|JSON_TABLE|JSON_EXTRACT|SKIP LOCKED|UTC_TIMESTAMP|information_schema|INFORMATION_SCHEMA|@@" -- 'tests/*.py' 'import_tests/*.py' 'integration_tests/*.py'
  ```

  This lists 34 files. The largest:

  | File | Lines |
  |---|---|
  | `tests/opus_import/test_importdb_mysql.py` | 42 |
  | `tests/opus_import/test_fresh_import.py` | 16 |
  | `tests/benchmarks/test_incremental.py` | 12 |
  | `tests/benchmarks/test_option_prototypes.py` | 10 |
  | `tests/benchmarks/test_deploy_steps.py` | 8 |
  | `import_tests/test_fresh_import.py` | 8 |
  | `tests/opus_app/test_sql_builder.py` | 7 |
  | `tests/benchmarks/test_bench_server.py` | 7 |

- **What else:**
  - `integration_tests/apps_db_tests/test_search.py` pins the exact backtick SQL the
    builder emits: ``grep -cE "expected = '.*`" integration_tests/apps_db_tests/test_search.py``
    gives 71.
  - `integration_tests/test_api/test_ascii_columns_api.py` pins case-insensitivity and
    accent folding: the behavior group 5 must keep.
  - The import suite reaches MySQL through `MySQLdb` in `import_tests/tools/golden_io.py`.
    It reads `information_schema.TABLES`, `VIEWS`, `COLUMNS` and `KEY_COLUMN_USAGE`
    (`CONSTRAINT_NAME = 'PRIMARY'`).
  - `table_columns` returns "MySQL data type" names into the goldens.
  - `encode_value` renders values by `str()`.
  - `import_tests/tools/build_run.py` lines 390, 936 and 963 write `brand = "MySQL"`,
    `CREATE DATABASE` and `DROP DATABASE IF EXISTS`.
- **PostgreSQL:** the goldens that name data types (`DATA_TYPE` values such as `int`,
  `double`, `varchar`) change names. Everything with "MySQL" in a fixture changes.

---

## 12. Documentation stating MySQL as fact — mechanical

- **Command:** `git grep -c -i mysql -- docs README.md` lists 22 files
  (`git grep -l -i mysql -- docs README.md | wc -l`). The largest:

  | File | Lines |
  |---|---|
  | `docs/dev_guide_database_schema.rst` | 36 |
  | `docs/dev_guide_benchmarks.rst` | 34 |
  | `docs/dev_guide_import_db.rst` | 21 |
  | `docs/user_guide_installation.rst` | 12 |
  | `docs/user_guide_database_server.rst` | 11 |

- **Statements that would become false rather than merely renamed:**
  - the collation section of `dev_guide_database_schema.rst` (lines 419–433);
  - the 64-index limit (same file, "The Use of SQL Indexes");
  - "MySQL 8.0.19 or later" (`user_guide_installation.rst:86`);
  - the ICU regular-expression promise (`gettingstarted.html:79`,
    `dev_guide_webapp_search.rst:77`).

---

## What the capture needs from a translator

`benchmarks/scenarios/queries.sql` was written from MySQL's general log after mysqlclient
interpolated the parameters. So every value is a literal in MySQL syntax, and backslashes
are doubled as MySQL string literals.

### Shape

- `grep -c "^-- block:" benchmarks/scenarios/queries.sql` gives 96 blocks.
- `cap ALL` gives 883 statements.
- No DDL: `cap 'CREATE |DROP |ALTER |TRUNCATE'` gives 0.
- No `REPLACE`: `cap 'REPLACE INTO'` gives 0.

### Statement classes

`cap` cannot tell ORM reads from builder reads, so the read rows come from the classifier
below. Paste it into a file (outside the repository) and run
`python3 -I that_file benchmarks/scenarios/queries.sql`:

```python
import collections, re, sys
stmts, cur = [], None
for line in open(sys.argv[1], encoding='utf-8').read().splitlines():
    if line.startswith('-- block: '):
        cur = None
    elif line.startswith('-- statement: connection '):
        cur = ['']; stmts.append(cur)
    elif cur is not None:
        cur[0] = cur[0] + '\n' + line if cur[0] else line
def cls(t):
    t = t.rstrip().removesuffix(';').rstrip(); w = t.split(None, 4)
    f = w[0].upper() if w else ''; s2 = w[1].upper() if len(w) > 1 else ''
    if t == 'None': return 'None (no statement text)'
    if f in {'COMMIT', 'ROLLBACK', 'START', 'BEGIN'}: return 'transaction control'
    if f == 'SET' and s2.startswith('AUTOCOMMIT'): return 'set autocommit'
    if f == 'SET': return 'session state SET'
    if f == 'SELECT' and '@@' in t and 'FROM' not in t.upper(): return 'session state SELECT @@'
    if f in ('INSERT', 'REPLACE') and re.search(r'\bSELECT\b', t): return f'{f} ... SELECT'
    if f in ('INSERT', 'REPLACE', 'UPDATE', 'DELETE'): return f'write {f}'
    if f == 'SELECT':
        if '`, `' in t or re.search(r'AS `a` FROM|AS `__count`|ON \(`', t) or re.match(r'SELECT `(\w+)`\.`(\w+)` AS `\2` FROM', t):
            return 'read: Django ORM'
        return 'read: hand-written raw SQL' if '`' not in t else 'read: sql_builder'
    return 'other: ' + f
for k, v in sorted(collections.Counter(cls(s[0]) for s in stmts).items()): print(f'{v:5d}  {k}')
```

| Class | Statements | Notes |
|---|---|---|
| read: Django ORM | 193 | |
| read: hand-written raw SQL | 155 | 133 `SELECT result_count, results_built_at, search_hash FROM user_searches WHERE id = N` and 22 of the same `FOR UPDATE` |
| read: sql_builder | 84 | |
| `INSERT ... SELECT` | 22 | the search builds |
| write `UPDATE` | 67 | 22 `UPDATE user_searches ... UTC_TIMESTAMP()`; the rest are Django session updates |
| write `INSERT` | 17 | `django_session` |
| session state `SET` | 46 | 44 `SET SESSION innodb_lock_wait_timeout`, 1 `SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED`, 1 `SET NAMES utf8mb4` |
| session state `SELECT @@` | 23 | 22 `SELECT @@SESSION.innodb_lock_wait_timeout`, and Django's connection probe `SELECT VERSION(), @@sql_mode, @@default_storage_engine, @@sql_auto_is_null, @@lower_case_table_names, CONVERT_TZ(...)` |
| `set autocommit` | 170 | |
| transaction control (`commit`) | 84 | |
| `None` | 22 | the log's text for a statement it did not record; not SQL |

The total is 883. The notes were checked with `cap`:

| Command | Statements |
|---|---|
| `cap 'SELECT result_count, results_built_at, search_hash FROM user_searches WHERE id = \d+;'` | 133 |
| `cap 'search_hash FROM user_searches WHERE id = \d+ FOR UPDATE'` | 22 |
| `cap 'UPDATE user_searches'` | 22 |
| `cap '^\s*UPDATE'` | 67 |
| `cap '^\s*INSERT INTO \x60django_session\x60'` | 17 |
| `cap '^\s*None;'` | 22 |
| `cap '(?i)^\s*commit'` | 84 |
| `cap '(?i)^\s*set autocommit'` | 170 |
| `cap '^\s*(SET\|set) '` | 216, which is 170 + 46 |

### MySQL-only constructs, with the statements carrying each

Each count is `cap '<pattern>'`.

| Construct | Pattern | Statements | PostgreSQL |
|---|---|---|---|
| Backtick identifiers | `\x60` | 361 | `"` |
| `/*+ MAX_EXECUTION_TIME(n) */` | `MAX_EXECUTION_TIME` | 2 | `SET LOCAL statement_timeout` |
| `UTC_TIMESTAMP()` | `UTC_TIMESTAMP\(\)` | 22 | `now() AT TIME ZONE 'UTC'` or `clock_timestamp()` |
| `@@` variables | `@@` | 23 | `current_setting(...)`, or drop |
| `innodb_lock_wait_timeout` (`SELECT` and `SET`) | `innodb_lock_wait_timeout` | 66 | `lock_timeout` |
| `SET NAMES` | `(?i)^\s*SET NAMES` | 1 | drop; client encoding |
| `set autocommit` | `(?i)^\s*set autocommit` | 170 | drop; the driver's transaction state |
| `CONVERT_TZ` | `CONVERT_TZ` | 1 | drop (Django's MySQL probe) |
| `VERSION()` | `VERSION\(\)` | 1 | `version()`, or drop with the probe |
| MySQL string-literal escapes | `\\\\` (a doubled backslash) | 1 | unescape: `'%COISS\\_%'` becomes `'%COISS\_%'` under `standard_conforming_strings` |
| Case-insensitive `LIKE` | `\bLIKE\b` | 2 | `ILIKE`, or a collation (group 5) |
| `ORDER BY` relying on NULLs-first | `ORDER BY` | 135 statements carry `ORDER BY`; at least 22 sort the nullable `time1` and 56 the nullable `sub_heading` | add `NULLS FIRST` / `NULLS LAST` |
| Collation-dependent `=` on strings | `= \x27[^\x27]*\x27` | 229 | group 5 |

Constructs the code can emit that the capture does not hold (each `cap` gives 0):
`STRAIGHT_JOIN`, `REPLACE INTO`, `\b(RLIKE|REGEXP)\b`, `IGNORE INDEX`, `JSON_EXTRACT`,
`SKIP LOCKED`, `MOD\(`, `LIMIT \d+\s*,`, `\bOFFSET\b`, `COUNT\(DISTINCT`, and `"` (no
double-quoted strings).

Portable constructs present, which a translator passes through:

| Construct | Pattern | Statements |
|---|---|---|
| `FOR UPDATE` | `FOR UPDATE` | 22 |
| `ROW_NUMBER() OVER` | `ROW_NUMBER\(\) OVER` | 22 |
| `LIMIT n` | `\bLIMIT \d+\b` | 121 |
| `IN (...)` | `\bIN \(` | 20 |
| `EXISTS` | `\bEXISTS\b` | 9 |
| `BETWEEN` | `\bBETWEEN\b` | 44 |
| `DISTINCT` | `\bDISTINCT\b` | 8 |
| `GROUP BY` | `GROUP BY` | 17 |
| `LEFT JOIN` | `LEFT JOIN` | 54 |
| derived tables `JOIN (SELECT` | `JOIN \(SELECT` | 46 |
| `IS NULL` | `IS NULL` | 5 |
| `MIN(` / `MAX(` | `\b(MIN\|MAX)\(` | 3 |
| datetime literals | `'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d` | 91 |
| `e0` float literals | `\d\.\d+e0\|\de0\b` | 14 |

- Every derived table in the capture is aliased, so PostgreSQL before 16 accepts them.
  - ``grep -oE "JOIN \(SELECT[^;]*" benchmarks/scenarios/queries.sql | grep -cE "\) AS \`results\`"``
    gives 46 of the 46 `JOIN (SELECT` lines.
  - ``grep -oE ",\(SELECT[^;]*" benchmarks/scenarios/queries.sql | grep -cE "\) AS \`[a-z_0-9]+\`"``
    gives 24 of the 24 comma-joined ones (`grep -cE ",\(SELECT"` on the same file).
- The `GROUP BY` statements are mult counts over `obs_general.instrument_id`,
  `observation_type`, `obs_general_target_name.mult_id` and
  `obs_type_image.image_type_id`, through a comma join with the `search_results` derived
  table. They group by the selected column, so PostgreSQL accepts them.

### What this means for D2

The capture's MySQL-only surface is small:

- identifier quoting;
- one optimizer hint;
- session statements to drop or map;
- `UTC_TIMESTAMP()`;
- string-literal unescaping;
- `NULLS FIRST`/`LAST` on `ORDER BY`.

The constructs in the code but not the capture are those listed above as giving 0. A
translator for the code rather than the capture must handle those too.

---

## What the schema needs from a copy

From the schema files (`src/opus_import/table_schemas/*.json`, 42 files) and
`MYSQL_FIELD_TYPE_SQL`:

### Column types

The type counts and the map are in 7.1. Beyond those:

- `varcharN` becomes `varchar(N)`, or `text` with a `CHECK`.
- `text` becomes `text`.
- `enum` becomes a PostgreSQL enum type or `varchar` with a `CHECK` (7.4).
- `JSON` becomes `jsonb` or `json`.
- `datetime` becomes `timestamptz` or `timestamp` (7.5).
- `binary(32)` becomes `bytea`, with an optional length `CHECK`.

### Collations

- 22 columns are `ascii_general_ci`.
- Every other string column is `utf8mb4_0900_ai_ci`, by the server default. Confirm on a
  live schema.
- Each needs the D3 choice (5.5).

### Keys

Counted with
`grep -ohE '"(primary_key|unique|key|foreign_key|constraint|field_autoincrement)"' src/opus_import/table_schemas/*.json | sort | uniq -c`,
and `grep -ohE '"field_key": *("[a-z]+"|true)' src/opus_import/table_schemas/*.json | sort | uniq -c`
for the `field_key` values. A `field_key` of `true`, a plain key, occurs 84 times.

| Entry | Count |
|---|---|
| `field_key: primary` | 31 |
| `field_key: unique` | 2 |
| `field_key: foreign` | 1 |
| `primary_key` | 8 |
| `unique` | 6 |
| `key` | 74 |
| `foreign_key` | 25 |
| `constraint` | 2 |
| `field_autoincrement` | 9 |

- The two constraints are `cart.json:48` (`CONSTRAINT all_fields UNIQUE (session_id,obs_general_id)`)
  and `definitions.json:31` (`CONSTRAINT term_context UNIQUE (term,context)`).
- `cart` has `on_delete: cascade`.
- Unique keys on collated text (`mult (field_id, value)`, the `mult_group` primary key,
  `definitions (term, context)`) take the D3 choice. A unique index under a deterministic
  collation admits rows MySQL refuses (group 2).
- The keys the fresh import keeps in the first pass (`create_time_keys`) are built later,
  in parallel, through `build_indexes` (`super.py`).
- PostgreSQL index names must be unique per schema (1.4).
- The keys a running import adds also live in INFORMATION_SCHEMA. Only a live schema
  shows the full set, including the junction tables `obs_general_target_name`,
  `obs_general_target_class` and `obs_surface_geometry_target`.

### Views

- One view: `obs_general` over `obs_general_rows`, `ALGORITHM=MERGE SQL SECURITY INVOKER`,
  with the generation predicate while a generation is pending.
- In PostgreSQL it becomes `CREATE VIEW ... WITH (security_invoker = true)`.
- The view's `DEFINER` (stripped by the dump scripts) has no PostgreSQL counterpart.

### Table options

- `ENGINE=INNODB` and `STATS_SAMPLE_PAGES=500`: drop, or map to statistics targets.
- Row format DYNAMIC (implied by the 3072-byte key limit): no counterpart.
- `AUTO_INCREMENT` next values: `setval`.

### Needs a live schema to confirm

- The default character set and collation of the production schema.
- The actual maxima of `uint4`, `uint8` and `mult_idx` columns (for the width choice).
- Whether any stored ASCII value ends in a space.
- Whether any `mult.value` differs from another only in case or accents within one field.
- Whether `opus_id` values ever contain `_`.
- The full index set after an import, including names.
