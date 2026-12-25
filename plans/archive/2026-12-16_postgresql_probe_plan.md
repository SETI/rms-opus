# PostgreSQL probe plan

Issue #352 asks whether PostgreSQL would serve OPUS better than MySQL, compared on
robustness, performance and overall functionality. This plan covers a **probe**: the
smallest piece of work that puts measured numbers and a costed list of changes in front
of the person deciding. It does not port OPUS. A port is a second stage with its own
plan, written only if the probe's report leads to a decision to go on.

## What the probe answers

1. **Read performance.** For the statements the web scenarios issue, how long does each
   take on PostgreSQL against MySQL, on the same rows, from a cold server and warm?
2. **Load performance.** How long does it take each server to bulk-load the same rows
   into an empty schema and then build the same secondary indexes? This stands in for
   the import's database work; the import pipeline itself is not run on PostgreSQL.
3. **Size.** Data and index bytes of the same schema on each server.
4. **Correctness risk.** Which statements return different rows on the two servers
   after translation, and why (collation, NULL ordering, regular-expression dialect,
   type coercion).
5. **Cost of a port.** Every MySQL-specific construct in the tree, each with the
   command that regenerates its list, its PostgreSQL equivalent, and whether the change
   is mechanical, a design decision, or a risk to how a search is computed.

## What the probe does not answer

The report says so in these words, so that no number is read for more than it is.

- The import pipeline's own speed on PostgreSQL (its Python, its staging, its table
  swap and generations). Only the bulk load and the index build are measured.
- The web application's end-to-end times. Django, the cache and the per-search table
  bookkeeping are not run against PostgreSQL; statements are timed at the database.
- Behaviour under concurrent writes, and anything about operations (backup, upgrade,
  monitoring) beyond what the documentation of each server states.

## Rules every step follows

- **Nothing shipped changes.** All new code is under `benchmarks/` and `tests/benchmarks/`,
  with its documentation in `docs/dev_guide_benchmarks.rst`. Nothing under `src/` is
  edited. The `[database] brand` setting keeps saying that only MySQL is implemented.
- **Same rows, same statements, same clock.** Both servers hold the rows of one MySQL
  import. Both are timed by one runner: client wall time to execute a statement and
  fetch every row, on a new connection per block. Server-side `EXPLAIN ANALYZE` timings
  are recorded for the plans but are never the compared figure, because the two servers'
  instrumentation costs differ.
- **Equal rows or it is reported.** A translated read is compared only if it returns the
  same rows on both servers: the same count and the same checksum over canonical row
  text, in order when the statement's `ORDER BY` is total, as a multiset otherwise. A
  statement that cannot be made equal is listed in the report with the reason. None is
  dropped silently.
- **Same memory.** Each server is given the same `memory_budget_gb` from
  `scenarios/server.toml`. MySQL reads its files with `O_DIRECT`, so its buffer pool is
  all the cache it has. PostgreSQL also uses the operating system's page cache, so its
  server runs in a systemd user scope whose `MemoryMax` is the budget: shared buffers
  and page cache together fit the figure. The two servers never run a timed step at the
  same time.
- **Same cold start.** MySQL's is a restart. PostgreSQL's is a stop, eviction of the
  data directory's files from the page cache (`posix_fadvise(POSIX_FADV_DONTNEED)` after
  a sync, which needs no privilege), then a start.
- **Documented tuning, not hand tuning.** `postgresql.conf` is rendered from a template
  in which every setting is the PostgreSQL documentation's rule applied to the budget,
  with the rule cited beside it, the way `my.cnf.template` is written. Durability is
  matched: `fsync`, `synchronous_commit` and `full_page_writes` stay on, as InnoDB's
  flush-at-commit and doublewrite stay on; `wal_level = minimal` matches
  `skip-log-bin`.
- **Measured or not said.** Every figure in the report comes from a result file under
  the results root and names it.
- **The machine is shared.** The idle rule of the benchmark guide applies to every timed
  run. Complete-scale work runs in a 48 GB scope (`systemd-run --user --scope -p
  MemoryMax=48G -p MemorySwapMax=0`), which rfrench approved for this probe on
  2026-12-16. Nothing is run with sudo. No other session's processes, worktrees or
  databases are touched, and the system MySQL server is not used.

## Steps

Each step names the class of agent that does it. Judgment (the plan, every decision
marked **D**, review findings, the numbers, the recommendation) stays with the
orchestrator. Agents do not commit, push or open pull requests; the orchestrator commits
after reading each step's diff.

### S1. PostgreSQL binaries (Sonnet)

Find the current stable PostgreSQL major release on postgresql.org (not from memory).
Download its source tarball into `~/opt/downloads`, check it against the published
SHA-256, and build it with the contrib modules into `~/opt/postgresql/postgresql-<version>`.
Report the version, the configure line, which optional libraries were found (ICU in
particular: its headers may be absent, in which case build `--without-icu` and say so),
and the output of `postgres --version` and `pg_config --configure`.

### S2. Port inventory (Opus, read-only)

Write `critiques/archive/2026-12-16_postgresql_port_inventory.md`: every MySQL-specific
construct in `src/`, `tests/`, `import_tests/`, `integration_tests/`, `benchmarks/`,
`scripts/` and `docs/`, grouped by kind. For each group: the command that regenerates
the list, the PostgreSQL equivalent, and a class (mechanical; design decision; risk to
how a search is computed). It names every place text is compared or sorted and what
collation it relies on, every place NULL ordering matters, and every regular expression
handed to the server. It makes no recommendation.

### S3. MySQL side at test scale (Sonnet)

Create the worktree's virtual environment (`pip install -e ".[dev,benchmarks]"`),
bring up the harness-owned MySQL server, and run the existing harness at test scale:
an import, then `bench_db --dump-queries`, so that a test-scale schema and its capture
exist for the steps below. No code changes.

### S4. The owned PostgreSQL server (Opus)

`benchmarks/pg_server.py`, `scenarios/postgresql.conf.template`, a `[postgresql]` table
in `scenarios/server.toml`, `psycopg` in the `benchmarks` extra, unit tests, and the
guide's section. It mirrors `bench_server`'s interface (init, start, stop, status,
socket only, a lock against two harness commands at once) and implements the memory
scope and the cold start above.

**D1 (decided 2026-12-16).** The template's settings are in the guide's "The
PostgreSQL tuning baseline". Three rulings:

- `random_page_cost` stays at its default. The documentation for PostgreSQL 19 gives
  no figure for solid-state storage, and it advises lowering the value only when the
  data fits in memory, which the complete-scale schema does not. Because a lower value
  is common practice on such storage, the runner (S7) times a second, declared planner
  variant with `random_page_cost = 1.1`, warm only, and the report shows both.
- `effective_cache_size` is the whole budget: the documentation defines it as shared
  buffers plus the kernel cache available to PostgreSQL, and the memory scope holds the
  two together to the budget.
- `max_wal_size` is the MySQL baseline's redo log capacity for the same budget. This is
  parity, not a documentation rule: at its default PostgreSQL would checkpoint far more
  often than MySQL during a load or a search build, for no reason but a default.

Everything else is the server's default, parallel query included.

### S5. Statement translation (Opus, alongside S4)

`benchmarks/pg_dialect.py`: turn a captured MySQL statement into its PostgreSQL
equivalent, or into a named reason it is not replayed (session state, transaction
control, a `SHOW`). Developed against the committed `scenarios/queries.sql` and the
test-scale capture. Each MySQL-only construct has one named rule (identifier quoting,
`STRAIGHT_JOIN`, optimizer hints, `REPLACE INTO`, `RLIKE`, NULL ordering, `LIMIT`
forms, and whatever else the capture holds), and the result records which rules each
statement used.

**D2 (decided 2026-12-16): rules of the probe's own, no parsing library.** The
inventory (`critiques/archive/2026-12-16_postgresql_port_inventory.md`, "What the capture needs
from a translator") measured the capture's MySQL-only surface, and it is small:
identifier quoting, one optimizer hint, session statements, `UTC_TIMESTAMP()`, string
literal escapes, NULL ordering and case-insensitive `LIKE`. A library would bring
rewrites nobody chose, each of which would then need auditing. The translator works on
tokens (a lexer that knows string literals, quoted identifiers and comments), never on
raw text with regular expressions. A statement holding a construct no rule covers is
refused by name, not passed through.

### S6. Schema and row copy (Opus, after S4)

`benchmarks/brand_copy.py`. With MySQL up: read each table's definition, write its
rows to a file in primary-key order, and record the type of every column. With
PostgreSQL up: create each table with its primary key alone, `COPY` the file in, build
the secondary indexes, add the foreign keys, recreate the views, `ANALYZE`. Then the
same files are loaded into an empty schema on MySQL in the same order of work (`LOAD
DATA`, then the secondary keys, then the foreign keys), so the two loads are timed on
the same footing. Each phase is timed per table; sizes are recorded per table on both.

**D3, text (decided 2026-12-16).** PostgreSQL was built without ICU (its headers are
not installed), so nondeterministic collations are not available. Every text column is
created `COLLATE "C"`, and MySQL's behaviour is kept by the translation, driven by a
**text profile** the copy measures from the rows themselves:

- **Order.** For each text column the copy measures whether byte order under `"C"`
  equals MySQL's order for the values actually stored: it reads the column's distinct
  values in MySQL's own order and checks that each one's bytes are strictly greater
  than the last, and that no two distinct values are equal under the column's
  collation. Where that holds, an `ORDER BY` on the column is left as it is. Where it
  does not, an `ascii_general_ci` column's sort key becomes `upper(column)`, which is
  that collation's order, provided the same check passes on the upper-cased values;
  each index holding such a column gets a twin with `upper(column)` in its place, so
  the translated sort can use an index wherever MySQL could. Any other text column
  whose order differs has no exact equivalent without ICU; its sorts are left as they
  are and a difference in order is reported.
- **Equality.** A string literal compared with `=` is left as written. Where the rows
  returned then differ from MySQL's, the statement is reported; it is not patched
  until the orchestrator has read why.
- **`LIKE`.** It becomes `ILIKE`. Accent-insensitive matching on the two `utf8mb4`
  search columns is not reproduced, and a difference is reported.
- **NULLs.** An `ORDER BY` key that can be NULL gets `NULLS FIRST` when ascending and
  `NULLS LAST` when descending, and an index key on a nullable column is declared
  `NULLS FIRST`. A key that cannot be NULL is left alone in both places: PostgreSQL
  does not use a `NOT NULL` constraint to match an explicit `NULLS FIRST` to an index
  in the default order. The text profile therefore carries each column's nullability.

So a statement's verdict is one of: equal in order; equal as a multiset with the order
differing for a stated reason; different. Only the first two are timed for comparison.

**D3, types.** The agent proposes the type map (unsigned and narrow integers, `enum`,
JSON, `datetime`, `binary`, `char` and `varchar` lengths, auto-increment) from the
inventory and the live schema, with the reason for each choice; the orchestrator
decides before the copy is written.

### S7. The cross-brand runner (Opus, after S5 and S6)

`benchmarks/brand_probe.py`: for each block of the capture, run its statements on
each server by the rules above, cold and warm, several times; execute the statements
that build a per-search table into scratch tables on both, since building one is most
of a first search's time; check equality of rows; record plans. It writes one result
file per server in the existing result format, and a table that sets them side by side
by block and by statement. `benchmarks.compare` goes on refusing two brands; the probe
has its own renderer.

### S8. Test-scale session (Sonnet runs, orchestrator reads)

The whole chain at test scale under the ordinary memory cap. Gate: every statement is
either equal on both servers or individually explained. The orchestrator reads the
numbers for anything that says the method is wrong (a cold start that is not cold, a
plan that ignores an index the MySQL side uses, a memory scope that is not holding).

### S9. Review (Opus, a fresh agent; then CodeRabbit)

An agent that has seen none of the above reviews the code and the method from the
diff and this plan. The CodeRabbit command-line review runs on the branch. The
orchestrator rules on every finding.

Two reviewers ran, one on the method and the runner and one on the translator and the
copy. CodeRabbit read every changed file and reported nothing. The rulings that change
what the probe measures:

- **Text comparison.** PostgreSQL compares text by byte value (decision D3) and MySQL
  by a case- and accent-insensitive collation, so every text sort, grouping and
  comparison is cheaper on PostgreSQL by the design chosen for the copy. The design
  stands, because the rows were measured equal under it and a port could choose it;
  the report says so beside every figure it affects, and a second PostgreSQL copy with
  a linguistic collation measures what the choice is worth.
- **The same physical state.** MySQL is timed on the copy loaded from the row files,
  as PostgreSQL is, and on the import-built schema only as a control.
- **Parallel query.** A PostgreSQL variant with parallel query off is run beside the
  baseline, because one client on an idle machine flatters parallel plans.
- **Memory.** Both servers run in a scope of the same limit, each configured as its own
  documentation recommends; the limit and the peak are recorded, and the report states
  that the data each can hold in memory differs.
- **The load.** PostgreSQL's load is timed twice: by its fast path, which skips the
  write-ahead log, and with the rows logged. Verification is three-way always.
- **Totals.** A statement left out of a total is listed with its reason and with what
  each server did; a cold start is checked; a difference is called real only when the
  two servers' ranges of sessions do not overlap.

One ruling is rfrench's, given on 2026-12-17 after the test-scale copy with an ICU
collation returned some rows in an order other than MySQL's:

- **Sort order.** A port's sort order does not have to match MySQL's exactly, as long
  as it makes sense. A difference in the order of the same rows is therefore not a
  defect of PostgreSQL. The report lists where the order differs and says whether the
  order is a sensible one, and a port picks its collations and its placement of NULLs
  for what reads well, not for MySQL's order. The probe's copy and translation still
  reproduce MySQL's order where they can, because that is what lets the two servers'
  rows be checked equal statement by statement.

### S10. Complete-scale session (Sonnet runs, orchestrator reads)

In the 48 GB scope, on an idle machine: the MySQL import at complete scale with
`main`'s code; the capture; the row files; the MySQL load and timings; then, with
MySQL stopped, the PostgreSQL loads and timings. The timings are taken in at least
three sessions per server, alternating the servers, so each figure has a spread; one
more MySQL session runs on the import-built schema, and the sessions on the
linguistic-collation copy follow.

### S11. Report (orchestrator)

`critiques/archive/2026-12-16_postgresql_probe_report.md`: the five answers above with their
result files, what the probe does not show, and a recommendation on whether a port is
worth planning. rfrench decides. Nothing is posted to the issue and no pull request is
opened without their word.

## After the probe

If the decision is to go on, the port gets its own plan: PostgreSQL as a working second
brand for the import and the web application, the three test suites on both servers,
and the full import, web and database benchmarks. The inventory from S2 is its
starting list.
