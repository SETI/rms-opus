# The import on PostgreSQL: gate report

This is the report the import plan (`plans/archive/2026-12-18_postgresql_import_plan.md`)
calls for: whether an import made on PostgreSQL equals a MySQL import copied there,
what the import costs on each brand, and what the reviews of the stage found. It
describes the branch `pg-import` with the web application's branch and every
review fix merged (the code of commit `50f4618a`). The complete-scale runs, which
rfrench approved on 2026-12-21, were made at `bd5043c8`, which differs from `50f4618a`
in tests and documents only; they have a section of their own. The runs with six
importers of 2026-12-22 were made at `dc35e296`, which adds harness changes only.

Each result below says which commit it was measured at, because not every
measurement has been repeated on the final code. What has not been repeated is listed
under "What is owed".

## Summary

- `opus_import` with `brand = "PostgreSQL"` imports the test holdings into PostgreSQL
  16.16 and 19.0. The import suite passes on both and on MySQL 8.0 with the final code.
- A MySQL import copied into the application layout and an import made directly on
  PostgreSQL differ in nothing outside six stated classes of expected difference, by a
  comparer that exits 0 only then. None of the six is a difference in the data the
  import derives from the holdings. The comparison was made on imports of step I10
  and again on imports by the final code, with the same result.
- The golden API suite passed on both with the same outcome for every test, at I10
  and on the imports by the final code.
- On MySQL the import sends the statements it sent before the work, shown by a
  capture of every statement the import suite sends, compared at each step.
- The reviews found defects that the test-scale suite did not reach. The most
  serious was that the import on PostgreSQL would have failed at complete scale: a
  statement binds at most 65,535 values, and the import's id lists held up to
  100,000. All are fixed, each with a test that fails on the code before its fix.
- At test scale with one worker the PostgreSQL import took 0.94 of MySQL's time at
  I10. The timings are indicative only, for the reasons given with them.
- At complete scale the same comparison of a copy against a direct import exits 0,
  over 72,599,897 rows on each side. The PostgreSQL import took 0.80 of MySQL's time,
  in one session a brand and under memory conditions that differ; both are stated
  with the figures.
- The sequence production runs, `opus_import_all` with several importers at once,
  completes on PostgreSQL at complete scale. With six importers and both servers held
  to 24 GiB, the PostgreSQL import took 0.75 of MySQL's time, again in one session a
  brand: the importers' phase took the same time on both, and the finalization took
  0.23 of MySQL's.
- The web application was timed at complete scale on the schema a PostgreSQL import
  built, against MySQL on the schema a MySQL import built, each by six importers and
  each server held to 24 GiB, in three sessions a brand. After a cold start PostgreSQL
  took 0.58 of MySQL's time over the scenarios and served 2.2 to 3.2 times the
  requests under concurrency. Warm, the two do not differ in throughput, and the
  fetches of a page of results take longer on PostgreSQL. The import-built schema is
  slower than a copy of a MySQL import on those fetches. The import measured ran no
  `VACUUM`; an import that ends with one, timed the day after, is no faster on them.
  The copy's rows lie in id order and an import's do not, and whether that is the cause
  was not tested.
- An import by six importers and an import by one process hold the same rows once each
  mult id is read as the value it stands for, but for the spelling of one field's
  values, which follows the order the bundles arrive in on both brands and by the code
  before this work.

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

**An import made by the final code.** Since I10 the PostgreSQL import's own
statements have changed in ways the reviews asked for: table, view and schema
creation are serialized between concurrent importers; a packet of rows and a list of
ids stay within the limit on bound values; repointing the cart ignores case;
`import_bundle.bundle_number` is an identity column. Each change has live tests in
the import suite. So the whole comparison was made again on 2026-12-21 with the final
code: a MySQL import of the test holdings (session `i12m2`), its dump, reload, copy
into PostgreSQL 16.16 and verification (session `i12c2`), and an import made directly
into PostgreSQL 16.16 (session `i12p2`). Every step exited 0. The comparer exited 0
on the copy against the direct import, over the same 48 tables, one view and four
enum types, 38 tables digested and 1,449,527 rows on each side. The golden suite
passed 1,647 tests on a clone of each, and a comparison of the two runs test by test
is empty. The one test more than at I10 is a test the reviews added.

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

`scripts/run-all-checks.sh` on the same code: every gate passes, 6,811 unit tests. At
`bd5043c8`, which adds the test that ties `SCHEMA_VERSION` to the schema files, every
gate passes with 6,830, and at `dc35e296`, with the harness changes of 2026-12-22,
with 6,868.

**On GitHub.** The branch was pushed on 2026-12-22 and the test workflow started on
it by hand, since the workflows run by themselves only for pull requests into `main`.

- The first run (`fe814449`) passed the import suite on PostgreSQL 16, the job's first
  run there, and failed the MySQL job on the coverage floor alone: 76.15% against 79.
  That job measured by itself, and the suite on MySQL does not reach the PostgreSQL
  brand's statements.
- So each import job now measures what the suite reaches on its own brand, and a
  third job, Import Coverage, combines the two measurements and holds the floor
  (`4a605006`). On the second run the MySQL job passed 272 tests with 157 skipped and
  the PostgreSQL job 423 with 6 skipped. Alone they reach 76% and 78%; combined,
  81.92%, and the floor is now 81 by the rule beside it in `pyproject.toml`.
- Both runs fail the lint job's `pip-audit` step on an advisory against the installed
  `pillow`, as the nightly run on `main` of the same day does. It is not of this work
  and is left to its owner.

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
- **The importer's memory on PostgreSQL counts the server's processes.** The harness
  starts the server as its own child, and the sampler left out the postmaster alone,
  so the PostgreSQL figure sums the importer with the server's backends and background
  processes, each backend with its share of the shared buffers. A MySQL server is one
  process and was left out whole. The ratio of 1.27 therefore does not compare the two
  importers, and what part of the PostgreSQL figure is the server's cannot be read
  back from the result files. The sampler now leaves out a server's whole process
  tree; the sessions were not run again.

## Complete scale

Run on 2026-12-21 and 22 at `bd5043c8`, with the other sessions on the machine holding
back new heavy jobs while the two imports were timed.

**What was run.**

1. A timed import on MySQL 8.0.46 (session `i12cm2`).
2. Its dump, a reload into MySQL, a copy into PostgreSQL 16.16 in the application
   layout, and the copy tool's verification (`i12cc1`).
3. A timed import made directly on PostgreSQL 16.16 (session `i12cp1`).
4. The comparer on the copy against the direct import.

Each import is the harness's one-process mode: one `opus_import` invocation for each
bundle group, one bundle at a time with a pool of 24 workers, then the closing steps.
Each imported 985 bundles and 1,627,081 observations, exited 0 at every step, left an
empty error log and wrote the same number of lines to its warnings log.

**Equality.** The copy's verification exited 0: 48 tables and 531 columns equal
across the MySQL source, its reload and the copy, with every key, foreign key and
view present. The comparer exited 0 on the copy against the direct import: 48 tables,
one view and four enum types on each side, 38 tables digested, 72,599,897 rows on each
side, and no difference outside the classes of expected difference. The golden suite
was not run on these databases: its expected responses are those of the test holdings.

**Times.** One session a brand, so there is no spread within a brand to judge a
difference by.

| Metric | MySQL 8.0.46 | PostgreSQL 16.16 | PostgreSQL / MySQL |
| --- | --- | --- | --- |
| Whole import, s | 6,311 | 5,044 | 0.80 |
| Bundle imports, s | 5,911 | 4,864 | 0.82 |
| Finalization, s | 394.5 | 175.0 | 0.44 |
| Building the keys, s | 264.8 | 113.6 | 0.43 |
| Validation, s | 73.1 | 25.1 | 0.34 |
| Analyzing the tables, s | 4.97 | 1.92 | 0.39 |
| Largest bundle alone, s | 55.3 | 41.6 | 0.75 |
| Observations a second | 275.3 | 334.5 | 1.22 |
| Importer's peak memory (PSS), kB | 1.326e+07 | 2.152e+07 | 1.62 |
| Schema's size, bytes | 3.114e+10 | 3.833e+10 | 1.23 |

By bundle group the ratio ran from 0.74 (COISS, the longest on both) to 1.10 (EBROCC,
under seven seconds on both). The PostgreSQL import wrote 38.67 GB of write-ahead log; the
MySQL import wrote 26.82 GB of redo log.

What these figures can and cannot bear:

- **One session a brand.** The test-scale sessions spread by 0.5% to 2.7% within a
  brand; nothing measures the spread at this scale.
- **The servers' memory was not limited alike.** The PostgreSQL server ran in its
  24 GiB scope and reached the limit (the scope's peak is the limit; 12,699 limit
  events and no kill), which counts the page cache of its files. The MySQL server ran
  with no limit of its own, for the reason in the next paragraph, and its resident
  memory peaked at 24.33 GiB by a sample once a minute. `compare --brands` requires
  the same limit on both and so refuses the pair; the table is rendered from the two
  result files by a script in the evidence directory that uses the harness's own
  summary functions.
- **The importer's memory on PostgreSQL counts the server's processes**, as at test
  scale, so the ratio of 1.62 does not compare the two importers. The largest single
  process the PostgreSQL session recorded was 6.26 GiB resident, on a server with 6 GiB
  of shared buffers: the size of a backend that has touched every one of them, not of
  an importer. The MySQL session's largest was 3.49 GiB.
- **One process.** Neither session ran the sequence production runs, `opus_import_all`
  with several importers at once; the next section does.
- **The load at the start.** The gate opened at a one-minute load of 1.18 for MySQL
  and 1.14 for PostgreSQL. The MySQL run's own record reads 5.81, taken eight seconds
  later, after the harness had restarted the server; PostgreSQL's reads 1.11.

**MySQL under the harness's memory limit.** A first MySQL session (`i12cm1`), with
the server in the 24 GiB scope the harness gives it for a comparison, failed in its
finalization after every bundle had been imported: the kernel killed the server at
the scope's limit, three seconds into a key build on `obs_files`. The
harness sizes the buffer pool at 18 GiB, three quarters of the budget, and the import
sizes each key build's sort at a quarter of the pool, up to 4,294,967,295 bytes; the
pool, one such sort and the server's other memory pass 24 GiB. The sizing is the
import's on `main` as on this branch, so this is not of the PostgreSQL work. The
session was run again with the server unlimited (`i12cm2`), and its peak of 24.33 GiB
is consistent with that account. rfrench ruled on 2026-12-22 that the harness's
limited mode is to leave room for the key builds, and that the same sizing is not a
risk in production. A MySQL server started in its memory scope now has five eighths of
the budget as its buffer pool, 15 GiB of 24, and the scope's limit is the budget as
before; a server started without the scope keeps three quarters. The buffer pool's
size is held to one value within a result file and between compared results where both
record one: a run is refused a file, and a pair a comparison, when both record a pool
size and the two differ, and a result that records none is not checked. A command that
restarts the server refuses one whose pool its restarts would change.

## Complete scale with six importers

Run on 2026-12-22 at `dc35e296`, after rfrench asked for the parallel sequence to be
timed. `bench_import --coordinator` and `--importers` run on PostgreSQL: the harness
reads the bundle registry from the PostgreSQL schema. The other sessions on the
machine again held back new heavy jobs for the two timed sessions.

**What was run.** `opus_import_all` with six importers and 24 workers in all, which
registers the bundles, imports them from one queue and finishes the database:

1. An untimed import on PostgreSQL 16.16 at a 6 GiB budget (session `i13cq1`), to see
   that the sequence completes at this scale and what memory its importers take.
2. A timed import on MySQL 8.0.46 in its 24 GiB scope, with the 15 GiB pool (`i13cm1`).
3. A timed import on PostgreSQL 16.16 in its 24 GiB scope (`i13cp1`).

Each exited 0 with 985 bundles done and 1,627,081 observations. Both servers reached
their scope's limit and neither was killed; the MySQL server's resident memory peaked
at 21.2 GB by a sample once a minute, where the one before it had passed 24 GiB.

**Times.** One session a brand. `compare --brands` accepts the two result files.

| Metric | MySQL 8.0.46 | PostgreSQL 16.16 | PostgreSQL / MySQL |
| --- | --- | --- | --- |
| Whole import, s | 2,902 | 2,182 | 0.75 |
| Registration, s | 198.9 | 190.8 | 0.96 |
| Importers, s | 1,722 | 1,765 | 1.02 |
| Finalization, s | 975.9 | 220.6 | 0.23 |
| Observations a second | 945.1 | 922.1 | 0.98 |
| Importers' peak memory (PSS), kB | 1.815e+07 | 2.033e+07 | 1.12 |
| Schema's size, bytes | 3.323e+10 | 3.875e+10 | 1.17 |

The PostgreSQL import wrote 34.84 GB of write-ahead log; the MySQL import wrote
27.79 GB of redo log. The load gate opened at a one-minute load of 1.81 for MySQL,
after a wait of 90 seconds, and at 1.28 for PostgreSQL.

What these figures can and cannot bear:

- **One session a brand**, as before. The whole difference between the brands is in
  the finalization; the importers' phase differs by 2.5%, which one session a brand
  cannot tell from nothing.
- **MySQL's pool is the scoped one.** Its finalization took 975.9 s here and 394.5 s in
  the one-process session, which ran without a limit and with an 18 GiB pool; the two
  differ in the sequence as well as in the pool, so neither cause is separated here.
  An earlier MySQL import with six importers, by the code before this work, without a
  limit and with the 18 GiB pool, spent 1,232 s in its finalization.
- **The untimed session is not a figure.** It took 2,359 s on a 6 GiB server beside
  other work.
- **The importers' memory on PostgreSQL counts the server's processes**, as in the
  sessions above, so the ratio of 1.12 does not compare the importers. The untimed
  session, whose server had 1.5 GiB of shared buffers where the timed one had 6 GiB,
  recorded 1.817e+07 kB by the same sampler, against MySQL's 1.815e+07 kB, and a
  largest single process of 1.93 GiB against MySQL's 1.97 GiB. That is what the two
  would show if the importers took the same memory on both brands and the difference
  were the server's; it is one untimed session and does not measure it.

**Equality.** An import by several importers numbers its mult ids in the order the
values arrive, so the comparer, which compares ids, reports it different from an
import by one process, as it does at test scale. A script of the evidence directory
compares the tables that hold mult ids with each id read as the value it stands for,
by a count and an order-independent digest of the rows computed in the server:

- The two imports by six importers against each other: all 25 such tables the same.
- Each against the one-process import of `i12cp1`: 23 the same; `mult` and
  `obs_profile` different. The `mult` rows that differ are three values of
  `obs_profile.quality_score`, stored as `fair`, `good` and `poor` by the one-process
  import and as `FAIR`, `GOOD` and `POOR` by six importers, with the same labels.

The spelling is not of the PostgreSQL work. On MySQL the one-process import of
`i12cm2` holds the lower-case values, and both the six-importer import of `i13cm1`
and one made on 2026-12-17 by the code before this work hold the upper-case ones:
bundle sets give the field in different cases, and the first to arrive sets what is
stored.

`pg_compare` over every table, the one-process import of `i12cp1` against the timed
six-importer import of `i13cp1`, exits 1 with 46 differences
(`compare_direct_coordinator.txt`), and each is one of the kinds above:

- Four are the objects only an import by several importers has: the `import_process`
  table, its sequence, and its enum, which is reported as an enum and as a type. The
  table's six rows are the whole difference in row count, 72,599,897 against
  72,599,903.
- Fifteen are tables whose rows differ, and every one is among the 25 compared by
  value. Twenty-six are the columns of those tables that differ, and every one is a
  column the by-value comparison reads as a mult id.
- One is `mult.value`, the spelling above.

`table_names` and `partables` differ only in the column that holds a mult id,
`target_name` and `trigger_val`; their own ids are the same
(`logs/small_table_diff_cp1.log`). Every other table is equal as `pg_compare` reads it.

## The web application on a schema an import built

Every web figure before this one was taken on a copy: a MySQL import loaded into
PostgreSQL by the harness's `brand_copy`. On 2026-12-23 the application was timed on
the schema a PostgreSQL import itself built, served as that import and the server's
autovacuum left it. The harness ran no `ANALYZE`, `VACUUM`, `CLUSTER` or `REINDEX` on
it.

Nine sessions of three runs each, in the order M P C three times, on the code at
`473709a1`:

- **M**: MySQL 8.0.46 on `i13cm1`, the MySQL import by six importers.
- **P**: PostgreSQL 16.16 on `i13cp1`, the PostgreSQL import by six importers.
- **C**: PostgreSQL 16.16 on the copy of `i12cm2`, a MySQL import by one process.

Each server ran alone in a 24 GiB memory scope, every other harness server stopped.
Before each session the 1-minute load average was at or below 1.5. All nine sessions
exited 0. `compare --brands` renders M against P and P against C; it refuses M against
C, since that copy is of another import. A figure below is a brand's median of its
three sessions' medians, and two figures are **apart** when neither brand's range of
session medians overlaps the other's.

### MySQL against PostgreSQL, each on its own import

The sum of the 34 scenario wall clocks:

| State | MySQL | PostgreSQL | PostgreSQL / MySQL |
|---|---|---|---|
| db-cold | 91.94 s | 53.21 s | 0.58 |
| app-cold | 74.84 s | 41.97 s | 0.56 |
| warm | 0.48 s | 0.62 s | 1.28 |

Of the 78 request latencies, how many are apart and which brand is faster:

| State | Apart | PostgreSQL faster | MySQL faster |
|---|---|---|---|
| db-cold | 54 | 38 | 16 |
| app-cold | 57 | 39 | 18 |
| warm | 24 | 4 | 20 |

Under concurrency:

| Metric | MySQL | PostgreSQL | Ratio | Apart |
|---|---|---|---|---|
| db-cold, shared searches, requests a second | 3.87 | 12.33 | 3.19 | yes |
| db-cold, distinct searches, requests a second | 1.41 | 3.07 | 2.17 | yes |
| app-cold, shared searches, requests a second | 4.45 | 13.13 | 2.95 | yes |
| app-cold, distinct searches, requests a second | 1.50 | 4.66 | 3.12 | yes |
| warm, shared searches, requests a second | 1,182 | 1,191 | 1.01 | no |
| warm, distinct searches, requests a second | 1,676 | 1,600 | 0.96 | no |

- **Cold, PostgreSQL is faster where the time is.** Each of the 19 scenarios that take
  MySQL more than a second after a database cold start is apart and faster on
  PostgreSQL, at 0.18 to 0.93 of MySQL's time. The widest gap is the menu counts of a
  broad search, 5.06 s on MySQL and 0.89 s on PostgreSQL.
- **Cold, MySQL is faster on some short requests.** Autocompletion of a bundle id and
  the categories request take 1.5 to 2.2 times MySQL's time, at tens of milliseconds,
  and are apart.
- **Warm, the fetches of a page of results are slower on PostgreSQL.** They are 13 of
  the 20 warm latencies on which MySQL is the faster and apart; the widest is 2.6 times
  MySQL's, 5.0 ms against 13.0 ms. No warm request takes more than 54 ms on either
  brand.
- The server's largest `memory.peak` was 14.3 GB on MySQL and 10.6 GB on PostgreSQL.

### The import-built schema against the copy

On PostgreSQL 16.16 alone, the two schemas differ less than the brands do, and the
import-built one is the slower: the sum of the scenario wall clocks is 1.17 of the
copy's after a database cold start, 1.04 after an application cold start and 1.24 warm.
The page fetches carry the warm difference: the fetch that is 2.6 times MySQL's on the
import-built schema takes 5.4 ms on the copy.

The two were not built alike. The copy loads each table whole and ends with
`VACUUM (FREEZE, ANALYZE)`. The import runs no `VACUUM`, and its tables were written by
six importers at once. On 2026-12-23 no table of the import-built schema had been
vacuumed by hand, autovacuum had vacuumed each of them, and over the eleven largest
tables an import writes the share of pages marked all-visible was between 65.6% and
96.7%, against 99.6% or more for the same tables of the copy. The next section times
an import that ends with a `VACUUM`.

The import-built schema holds 49 tables and the copy 48; the one more is
`import_process`, which only an import by several importers has.

### After a `VACUUM` at the end of the import

On 2026-12-24 the import was run again by the code at `f6bcb644`, whose last finishing
step runs `VACUUM (ANALYZE)` on each table it covers. The session, `i14cp1`, was
arranged as `i13cp1` was: six importers, 24 workers, PostgreSQL 16.16 held to 24 GiB,
the importers in a memory scope of their own. It took 1,986.7 s, and `i13cp1` had taken
2,181.7 s, one session each. The import's log puts the settling of its 28 tables at
9 s, so the vacuum is a cost of seconds, and the 195 s between the two sessions is not
its doing.

Four web sessions of three runs followed, on the same code and the same server
arrangement, the load average at or below 1.5 before each:

- **V** (`v1`, `v2`, `v3`): the schema `i14cp1` built.
- **p4**: the schema `i13cp1` built, which no one has vacuumed by hand, served again
  between `v1` and `v2` to show what a day moves on an unchanged schema.

All exited 0. After them, 28 tables of the new schema carried a `last_vacuum`, and over
the eleven largest tables an import writes the share of pages marked all-visible was
between 99.82% and 100.00%.

The sum of the 34 scenario wall clocks, in seconds. M, P and C are the sessions of
2026-12-23 above:

| State | M | P | p4 | V | C |
| --- | --- | --- | --- | --- | --- |
| Database cold | 91.94 | 53.21 | 52.38 | 52.37 | 45.59 |
| Application cold | 74.84 | 41.97 | 41.44 | 41.31 | 40.21 |
| Warm | 0.48 | 0.62 | 0.58 | 0.57 | 0.50 |

- **The vacuum changes nothing that these sessions show.** V's sums are 1.000, 0.997
  and 0.980 of p4's. Of the 78 request latencies of each state, p4's figure lies
  inside the range of the three V sessions for 42, 38 and 33, and outside it about as
  often below as above (21 and 15, 20 and 20, 19 and 26).
- **A day moves the sums by 1% to 5%.** p4 is 0.98, 0.99 and 0.95 of P, on a schema
  nothing had changed.
- **The page fetches are as they were.** The 24 warm fetches of a page of results sum
  to 229 ms on M, 300 ms on P, 277 ms on p4, 281 ms on V and 240 ms on C. V is slower
  than M and apart on 11 of them and faster on 2, and slower than C and apart on 9 and
  faster on 2.
- **Against MySQL the comparison stands.** V takes 0.57 of MySQL's time over the
  scenarios after a database cold start and 0.55 after an application cold start, and
  serves 2.9 to 3.2 times the requests under concurrency after either. Of the 31
  requests that take MySQL half a second or more after an application cold start, 30
  are faster on V and apart; the other, a result count, takes 0.51 s on MySQL and
  0.57 s on V.

So the share of pages marked all-visible is not what makes the page fetches slower on
an import-built schema. The order of the rows is the difference that remains. By the
planner's statistics (`pg_stats.correlation`), over the eleven largest tables an
import writes, the stored order of the rows follows `obs_general_id` (`id`, for
`obs_general_rows`) with a correlation between -0.51 and -0.33 on each import-built
schema, and of 1.0000 on the copy for ten of them (0.11 for
`obs_surface_geometry_target`). The copy was loaded table by table from a dump of a
MySQL import by one process. **Whether the order of the rows is what the page fetches
pay for was not tested.** The same sessions on an import-built schema whose tables had
been rewritten in that order (`CLUSTER`) would say.

`compare --brands` sets two servers side by side and refuses files of different change
labels, so these figures come from `groups_compare.py`, which applies the harness's own
statistics to any two groups of result files; it reproduces the rendering of M against
P row for row.

### What these figures can bear

- Three sessions a brand, and the ranges overlap for many figures; the tables say which
  are apart.
- "Apart" is a weak test. Two sets of three sessions of one server come out apart for
  one figure in ten by chance (2 of the 20 ways to split six sessions in two), so of 78
  latencies about 8 would be apart with no difference between the servers, and of the
  24 page fetches about 2. A count near those says nothing; the counts above are 24 to
  57 of 78 and 11 and 13 of 24.
- V and p4 were timed a day after M, P and C.
- One process of another session ran for the first six minutes of the first MySQL
  session. The load average inside a session, 1.0 to 10.8, is the harness's own
  workers.
- M and P are imports of the same holdings by the same code. C is a copy of an earlier
  MySQL import, by one process.
- The copy is not what a deployment serves. It is here to say how much of the
  difference between the brands belongs to the layout the import leaves.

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

- **A second session a brand at complete scale**, if the import's ratios are to be
  relied on.
- **Whether the order of the rows makes the fetches of a page of results slower on an
  import-built schema** than on the copy and on MySQL. A `VACUUM (ANALYZE)` at the end
  of the import does not close the gap. The copy's tables lie in id order and an
  import's do not; no session has been timed on an import-built schema whose rows were
  put in that order. rfrench ruled on 2026-12-24 that the gap, milliseconds on a cached
  fetch, is not worth the test.
- **The spelling of `obs_profile.quality_score`'s values**, which depends on the order
  the bundles arrive in. Filed at rfrench's word as issue 1602, low priority. No effect
  was found in the web application, which returns labels and compares values without
  regard to case.
- **A comparer rule for mult ids**, if imports by several importers are to be compared
  by `pg_compare` itself rather than by a script.
- The scoped pool's share was set from one measurement at a 24 GiB budget. By the same
  arithmetic a budget below about 10.5 GiB does not leave room for the key builds of
  a complete-scale import; the smaller budgets' rule is unchanged.
- A timed comparison at test scale under the restored refusal, if one is wanted.
- `benchmarks/bench_import.py` and `importdb/mysql.py` are over the 1000-line limit.
- Six tests of the import pool fail with a worker ended abruptly when the gates run
  beside a heavy job, twice so far, and pass alone and in every other run. Not
  investigated.

## Where the evidence is

Under `port_evidence/` of the benchmark results area: `import_i0/` to `import_i11/`
for the steps, and `import_i12/` for the reviews, with a directory and a README for
each round of fixes (`fix_a`, `fix_b`, `race`, `ext_x`, `ext_y`, `ext_z`) and for the
merged code (`merged`). `import_i10/README.md` says how each file of the comparison,
the golden runs and the timings was made. `import_i12/final/` holds the test-scale
acceptance of the final code and `import_i12/complete/` the complete-scale runs, each
with a README. `import_i13/` holds the harness changes of 2026-12-22, their reviews,
the sessions with six importers and the comparisons by value.
`web_import_built/` holds the web sessions on an import-built schema: its
`run_complete.sh` is the driver of the nine complete-scale sessions, `logs/` their
logs and the two renderings of `compare --brands` (`complete_compare_M_P.md`,
`complete_compare_P_C.md`), and `complete/summarize.py` the script that counts a
rendering's rows.
`web_vacuumed/` holds the import that ends with a `VACUUM` and the web sessions on its
schema: `run_vacuumed.sh` is the driver, `logs/` holds its log, each step's log, the
catalog's figures after the sessions (`visibility_end.log`, by `visibility.py`), the
planner's correlations (`correlation.log`, by `correlation.py`) and the renderings of
`groups_compare.py` (`groups_*.md`).
