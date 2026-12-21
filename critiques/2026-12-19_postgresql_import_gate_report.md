# The import on PostgreSQL: gate report

This is the report the import plan (`plans/2026-12-18_postgresql_import_plan.md`)
calls for: whether an import made on PostgreSQL equals a MySQL import copied there,
what the import costs on each brand, and what the reviews of the stage found. It
describes the local branch `pg-import` with the web application's branch and every
review fix merged (the code of commit `50f4618a`). Everything in it is at test scale;
the complete-scale runs have not been made and wait for rfrench's word.

Each result below says which commit it was measured at, because not every
measurement has been repeated on the final code. What has not been repeated is listed
under "What is owed".

## Summary

- `opus_import` with `brand = "PostgreSQL"` imports the test holdings into PostgreSQL
  16.16 and 19.0. The import suite passes on both and on MySQL 8.0 with the final code.
- A MySQL import copied into the application layout and an import made directly on
  PostgreSQL differ in nothing outside six stated classes of expected difference, by a
  comparer that exits 0 only then. None of the six is a difference in the data the
  import derives from the holdings. The two imports compared were made at step I10;
  the comparison has been repeated on them with the final comparer, and has not yet
  been made on an import by the final code.
- The golden API suite passed on both with the same outcome for every test, at I10.
- On MySQL the import sends the statements it sent before the work, shown by a
  capture of every statement the import suite sends, compared at each step.
- The reviews found defects that the test-scale suite did not reach. The most
  serious was that the import on PostgreSQL would have failed at complete scale: a
  statement binds at most 65,535 values, and the import's id lists held up to
  100,000. All are fixed, each with a test that fails on the code before its fix.
- At test scale with one worker the PostgreSQL import took 0.94 of MySQL's time at
  I10. The timings are indicative only, for the reasons given with them.

## What was compared, and how

At I10 (commit `21c1f2e7`), one MySQL import of the test holdings (session `i10m1`)
was dumped, reloaded, copied into PostgreSQL 16.16 with `benchmarks.brand_copy
load-postgresql --application-layout` and verified against its MySQL source. Imports
of the same holdings were made directly into PostgreSQL 16.16 (sessions `i10p1` to
`i10p3`). Two schemas are compared by `python -m benchmarks.pg_compare`, whose exit
status is 0 for equal, 1 for different and 2 for refused.

The comparer was widened by the reviews. It now reads the whole schema from the
catalog: every table, column, index, constraint, view, enum type, collation and
sequence with its definition, options, owner and privileges; triggers, rules,
policies and extended statistics; every comment and security label; and every other
object of the schema by its kind and identity, so that an object on one side alone is
a difference. The rows are compared per table by their count and a digest, and per
column by its count of NULLs and a digest. `docs/dev_guide_benchmarks.rst` lists what
it compares and what it cannot.

Results on the I10 schemas, PostgreSQL 16.16:

| Compared | Comparer | Exit |
| --- | --- | --- |
| Copy `i10m1` against direct `i10p1` | at I10 | 0 |
| Copy `i10m1` against direct `i10p1` | widened (internal review) | 0 |
| Direct `i10p1` against direct `i10p2` | widened | 0 |
| Direct `i10p1` against the schema the deploy chain's `load_db.sh` loaded at I11 | widened | 0 |
| Copy `i10m1` against direct `i10p3` | final (`50f4618a`'s) | 0 |

At I10 the comparison covered 48 tables, one view and four enum types on each side,
38 tables digested, 1,449,527 rows on each side.

The six classes, each named in the comparer's report with its reason:

| Class | What the comparer does | Why the two differ |
| --- | --- | --- |
| `django_tables` | Leaves out the tables Django's migrations create | A copy carries MySQL's; a direct import has Django's PostgreSQL ones. The golden suite is their test |
| `identity_restart` | Compares an identity's next value as past the largest id held | A copy restarts past MySQL's counter. Applies only where the sequence is an identity column's on both sides |
| `not_null_names` | Compares the NOT NULL constraints of PostgreSQL 18 and later by column, with everything but their names | The server names the constraint from the table's temporary name. None on 16.16 |
| `run_facts` | Leaves out when a bundle or process ran, its process id and log path | Two runs of one import differ in them |
| `unordered_lists` | Digests `obs_preview.preview_images`' `viewables` list with its entries sorted | See below |
| `copy_record` | Leaves out the schema's own comment where it is a copy's completion record | `brand_copy` writes the record as the schema's comment; a direct import has none |

**The one difference in the data.** Before `unordered_lists` existed the comparer
exited 1 on `obs_preview.preview_images` alone: in 28,512 of 29,752 rows the
`viewables` list held the same entries in a different order, and in no row once each
list was sorted. Two imports made directly on PostgreSQL differed from each other in
the same way, in 28,495 rows. The import takes that list from `PdsViewSet.to_dict` in
the `pdsfile` package, which lists the members of a Python set. So the order varies
from one import to the next on either brand, and it is not a brand difference. The
import was not changed, so MySQL is sent what it was sent before. The class names that
one list in that one column; live tests show that an entry changed, missing or
repeated is still reported, and that the same reordering in a column the class does
not name is reported too.

**The golden suite** at I10, on a clone of the copy and on a clone of the direct
import: 1,646 passed on each, and a comparison of the two runs test by test is empty.

**Not yet compared: an import made by the final code.** Since I10 the PostgreSQL
import's own statements have changed in ways the reviews asked for: table, view and
schema creation are serialized between concurrent importers; a packet of rows and a
list of ids stay within the limit on bound values; repointing the cart ignores case;
`import_bundle.bundle_number` is an identity column. Each change has live tests in
the import suite. The end-to-end comparison of an import by this code against a copy
is owed; see "What is owed".

## The import suite

The whole of `pytest import_tests` on the final code (`50f4618a`), run by the
orchestrator:

| Server | Passed | Failed | Skipped |
| --- | --- | --- | --- |
| MySQL 8.0.46 | 274 | 0 | 160 |
| PostgreSQL 16.16 | 425 | 0 | 9 |
| PostgreSQL 19.0 | 429 | 0 | 5 |

On MySQL the skips are the tests of PostgreSQL's own layer and of the comparer, which
need a PostgreSQL server, and three that need a coverage file. On PostgreSQL they are
two tests of MySQL's own statements, the three that need a coverage file, and on
16.16 the comparer's cases for what only PostgreSQL 18 and later record. One test,
which sends an interrupt to its own process, counts here from a run in the foreground:
the driver had started the suites as background commands, which do not receive the
interrupt (`port_evidence/import_i12/merged/README.md`).

`scripts/run-all-checks.sh` on the same code: every gate passes, 6,811 unit tests.

The suite has not been run as an account that is not a superuser logging in as
itself, because the harness's servers admit only the account that runs them. The
privileges were measured another way, by binding a role with only the grants the
testing guide names to every session of a database: the suite passes but for the
tests the guide says need more, which skip naming what they lack, and four tests that
fail under the binding itself, since they end sessions that then belong to the
superuser login.

## MySQL is sent what it was sent

`import_tests/tools/sql_capture/` records every statement a run of the import suite
sends to MySQL, with its parameters, and compares two recordings. At each step of the
work the capture of the tree before the step was compared with the capture of the
tree after it. For the review fixes:

- The capture of the final code equals the capture of the import fixes' own tree.
- Against the capture of the code before the external-review fixes (`b72600d4`) it
  differs only in three tests that the later tree adds. No test that both hold
  differs.

The comparison has limits, which its report states each time. Tests that poll or
race are compared in a bounded form: not the order of units within a stream, nor how
many times a polled statement was sent. And one capture in this stage differed from
three others of the same and the following tree in two timing-dependent places on the
tests' side: one more poll of a lock, and one more connection opened by an importer
before the test ended it.

## What the reviews found

Internal reviews of the import and of the harness and deploy chain, then the
CodeRabbit CLI and astra on the whole stage in three batches. The plan's notes for I12
give each finding's disposition. The findings that mattered:

- **The limit on bound values** (external). A PostgreSQL statement binds at most
  65,535 values. The import deleted, retired and restored observations with id lists
  of up to `transaction_rows` (100,000 by default), and wrote 1,000-row packets
  whatever the table's width, which passes the limit for a table of more than 65
  columns when rows are written by INSERT rather than by the bulk load. The test
  holdings reach neither. On PostgreSQL the id lists are now bound as one array and a
  packet is sized from the limit; MySQL's statements are unchanged. Shown live on
  16.16 and 19.0: 65,535 values accepted, 65,536 refused; the new tests fail on the
  code before and pass after; the array form uses the primary key's index.
- **Races between concurrent importers** (found by a failing suite run). Several
  importers creating the view, or the schema, at once could fail with a unique
  violation in PostgreSQL's catalog. Both creations now take a lock first.
- **The comparer could miss a difference** (internal and external). It read too little
  of the schema, which the internal review widened; and it took the schema's name out
  of string literals as well as identifiers, relaxed the next-value check for every
  owned sequence, and could fail on a column named as one of its own aliases. Seven
  live cases now fail on the comparer before and pass after.
- **The benchmark could destroy a copy** (external). A direct import run dropped its
  target schema unconditionally, and a copy keeps the name a run of the same label
  uses. A schema carrying a copy's completion record is no longer dropped.
- **Tests removed what they had not made** (external): a database-wide extension,
  foreign-data wrapper, server and publication, and the database's own statement
  timeout. They now remove only their own.
- **The deploy chain misread names** (external): a schema whose owner's name holds a
  space was loaded under the source's name and reported as success; a database name
  holding `=` or starting `postgresql://` was read as a connection string; `001` and
  `1` were one name. Each was reproduced through the chain's own scripts on both
  servers and is fixed.

Declined, with reasons in the plan: a schema literally named `obs_general` is mapped
to `obs_general_rows` (MySQL's brand does the same, and no schema has that name); the
served-database check does not compare the host (the MySQL chain never did, and the
guide says so).

## Import times at test scale

Measured at I10 (commit `21c1f2e7`) and not repeated since. Three sessions a brand,
alternating, PostgreSQL 16.16 at MySQL's 24 GiB budget, one import worker. A figure
is the median of three sessions; the spread within a brand was 0.5% to 2.7%.

| Metric | MySQL 8.0.46 | PostgreSQL 16.16 | PostgreSQL / MySQL |
| --- | --- | --- | --- |
| Whole import, s | 405.6 | 380.7 | 0.939 |
| Bundle imports, s | 364.9 | 346.9 | 0.951 |
| Finalization, s | 35.26 | 28.61 | 0.812 |
| Incremental import, s | 127.7 | 103.1 | 0.807 |
| Largest bundle alone, s | 80.53 | 76.8 | 0.954 |
| Building the keys, s | 8.948 | 2.564 | 0.287 |
| Analyzing the tables, s | 0.4483 | 0.9331 | 2.08 |
| Server's peak memory, bytes | 3.632e+09 | 1.480e+09 | 0.408 |
| Importer's peak memory (PSS), kB | 7.194e+05 | 9.152e+05 | 1.27 |
| Schema's size, bytes | 7.945e+08 | 7.956e+08 | 1.001 |

A PostgreSQL import wrote 823 to 833 MB of write-ahead log; a MySQL import wrote 560
to 562 MB of redo log.

These are indicative only:

- Test scale holds 29,752 observations where complete scale holds 1,627,081.
- One worker. The complete-scale import runs many, and how the two servers behave
  under concurrent loading is not measured here.
- The PostgreSQL sessions ran with the harness's MySQL server idle beside them. The
  tool now refuses that, as the web benchmark does, and the sessions were not run
  again because the machine was no longer held quiet.
- The result files of these sessions predate the `import_measurement` entry a
  comparison of the brands now requires, so `compare --brands` refuses them; the
  figures above were rendered before it did.

## What is different on PostgreSQL

None of these changes what an import of the holdings holds; each is a behavior of the
import's own machinery. `docs/user_guide_installation.rst` and
`docs/dev_guide_import_db.rst` describe them.

- Foreign keys stay checked during a bundle import, so a parent table is loaded before
  its child. MySQL's order is unchanged.
- A foreign key is added checked: an orphan row fails the step that adds the key.
- Text holding a NUL character is refused.
- Identifiers have signed ceilings: 32,767 for a mult id, 2,147,483,647 for an
  observation id. No stored value at test or complete scale is past them;
  `obs_files.size`, the one column that is, is a `bigint`.
- Names of generated objects (keys, indexes, sequences) are cut at 63 bytes with a
  digest where the table and column names are long.
- A packet of rows of a wide table carries fewer rows, and a list of ids is bound as
  one array, so that no statement passes the limit on bound values.
- Named locks are session advisory locks, and the creation of a table, of the view and
  of the schema each waits for a lock so that concurrent importers do not collide.

## What is owed

- **The test-scale acceptance of the final code**: a MySQL import, its copy, a direct
  PostgreSQL import, the comparison of the two, and the golden suite on each. It was
  started on 2026-12-21 and stopped: the file server that holds the holdings was
  taking about a second to list a directory, so each invocation of the import waited
  some ten minutes before it reached the database, where a whole test-scale import
  had taken under seven. It needs only that server to answer at its usual speed.
- **Complete scale**: the equality check and the import times with the production
  number of workers. It needs a MySQL import and a PostgreSQL import of this code, the
  copy of the first, and the comparison; an idle machine; and, by the estimate from
  the earlier complete-scale MySQL import, more memory than the 30 GB this work may
  use without asking (a 24 GiB server beside an import tree of some 17 to 22 GB).
  The limit on bound values was the kind of defect only this scale reaches, and it
  was found by review, not by a run.
- A timed comparison at test scale under the restored refusal, if one is wanted.
- The CI job that runs the import suite on PostgreSQL has never run on GitHub: the
  stage is not pushed.
- Nothing ties `SCHEMA_VERSION` to the contents of the schema files.
- `benchmarks/bench_import.py` and `importdb/mysql.py` are over the 1000-line limit.
- Six tests of the import pool fail with a worker ended abruptly when the gates run
  beside a heavy job, twice so far, and pass alone and in every other run. Not
  investigated.

## Where the evidence is

Under `port_evidence/` of the benchmark results area: `import_i0/` to `import_i11/`
for the steps, and `import_i12/` for the reviews, with a directory and a README for
each round of fixes (`fix_a`, `fix_b`, `race`, `ext_x`, `ext_y`, `ext_z`) and for the
merged code (`merged`). `import_i10/README.md` says how each file of the comparison,
the golden runs and the timings was made.
