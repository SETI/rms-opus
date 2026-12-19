# The import on PostgreSQL: gate report

This is the report the import plan (`plans/2026-12-18_postgresql_import_plan.md`)
calls for after its step I10: whether an import made on PostgreSQL equals a MySQL
import copied there, and what the import costs on each brand. It is written at commit
`21c1f2e7` of the local branch `pg-import`. Everything in it is at test scale; the
complete-scale runs have not been made and wait for rfrench's word.

## Summary

- `opus_import` with `brand = "PostgreSQL"` imports the test holdings into PostgreSQL
  16.16 and 19.0. The import suite passes on both and on MySQL 8.0.
- A MySQL import copied into the application layout and an import made directly on
  PostgreSQL differ in nothing outside five stated classes of expected difference,
  by a comparer that exits 0 only then. None of the five is a difference in the data
  the import derives from the holdings.
- The golden API suite passes on both, with the same outcome for every test.
- At test scale with one worker the PostgreSQL import takes 0.94 of MySQL's time. The
  timings are indicative only, for the reasons given with them.
- On MySQL the import sends the statements it sent before the work, shown by a
  capture compared at each step.

## What was compared, and how

One MySQL import of the test holdings (session `i10m1`) was dumped, reloaded, copied
into PostgreSQL 16.16 with `benchmarks.brand_copy load-postgresql
--application-layout` and verified against its MySQL source. One import of the same
holdings was made directly into PostgreSQL 16.16 (session `i10p1`). The two schemas
were compared by `python -m benchmarks.pg_compare`, which reads the structure from the
catalog (tables, columns with their order, type, collation, nullability, default and
identity, index and constraint definitions, the view, enum labels in order, sequences)
and the rows as a count and a digest for every table and every column. Its exit status
is 0 for equal, 1 for different and 2 for refused.

Result: exit 0, "no difference outside the classes of expected difference"; 48 tables,
one view and four enum types on each side, 38 tables digested, 1,449,527 rows on each
side.

The five classes, each named in the comparer's report with its reason:

| Class | What the comparer does | Why the two differ |
| --- | --- | --- |
| `django_tables` | Leaves out the tables Django's migrations create | A copy carries MySQL's; a direct import has Django's PostgreSQL ones. The golden suite is their test |
| `identity_restart` | Compares an identity's next value as past the largest id held | A copy restarts past MySQL's counter. Here every next value was the same on both sides |
| `not_null_names` | Compares NOT NULL by nullability, not by constraint name | PostgreSQL 18 and later name the constraint from the table's temporary name. None on 16.16 |
| `run_facts` | Leaves out when a bundle or process ran, its process id and log path | Two runs of one import differ in them |
| `unordered_lists` | Digests `obs_preview.preview_images`' `viewables` list with its entries sorted | See below |

**The one difference found.** Before the fifth class existed the comparer exited 1 on
`obs_preview.preview_images` alone: in 28,512 of 29,752 rows the `viewables` list held
the same entries in a different order, and in no row once each list was sorted. Two
imports made directly on PostgreSQL (`i10p1` and `i10p2`) differed from each other in
the same way, in 28,495 rows. The import takes that list from `PdsViewSet.to_dict` in
the `pdsfile` package, which lists the members of a Python set and describes the order
as not stable across processes. So the order varies from one import to the next on
either brand, and it is not a brand difference. The import was not changed, so MySQL
is sent what it was sent before. The class names that one list in that one column;
live tests show that an entry changed, missing or repeated is still reported, and that
the same reordering in a column the class does not name is reported too.

**The golden suite** on a clone of the copy and on a clone of the direct import: 1,646
passed on each, and a comparison of the two runs test by test is empty.

## The import suite

Run by the agent that did the step, not repeated by the orchestrator:

| Server | Passed | Failed | Skipped |
| --- | --- | --- | --- |
| MySQL 8.0.46 | 270 | 0 | 29 |
| PostgreSQL 16.16 | 294 | 0 | 5 |
| PostgreSQL 19.0 | 294 | 0 | 5 |

The PostgreSQL skips are two tests of MySQL's own statements and three that need a
coverage file; MySQL's include the tests of PostgreSQL's own layer and of the
comparer, which need a PostgreSQL server. Coverage of `opus_import` by the suite on MySQL is 76.479% against
76.476% before the work. The suite on PostgreSQL covers 92% of the PostgreSQL brand's
package.

On PostgreSQL 19.0 the constraint names of `not_null_names` are real: after a swap a
table's NOT NULL constraints keep the name of the temporary table, and a second swap
adds a digit. Nothing fails; the suite's catalog comparison leaves those names out, and
a test swaps one table twice.

The orchestrator ran `scripts/run-all-checks.sh` on the committed tree: every gate
passes, 6,266 unit tests.

## Import times at test scale

Three sessions a brand, alternating, PostgreSQL 16.16 at MySQL's 24 GiB budget, one
import worker. A figure is the median of three sessions; the spread within a brand was
0.5% to 2.7%.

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

## What is different on PostgreSQL

None of these changes what an import of the holdings holds; each is a behavior of the
import's own machinery:

- Foreign keys stay checked during a bundle import, so a parent table is loaded before
  its child. MySQL's order is unchanged.
- A foreign key is added checked: an orphan row fails the step that adds the key.
- Text holding a NUL character is refused.
- Identifiers have signed ceilings: 32,767 for a mult id, 2,147,483,647 for an
  observation id. No stored value at test or complete scale is past them;
  `obs_files.size`, the one column that is, is a `bigint`.
- Names of generated objects (keys, indexes, sequences) are cut at 63 bytes with a
  digest where the table and column names are long.

## What is owed

- **Complete scale**: the equality check and the import times with the production
  number of workers. It needs a MySQL import and a PostgreSQL import at this commit,
  the copy of the first, and the comparison; an idle machine; and, by the estimate
  from the earlier complete-scale MySQL import, more memory than the 30 GB this work
  may use without asking (a 24 GiB server beside an import tree of some 17 to 22 GB).
- A timed comparison at test scale under the restored refusal, if one is wanted.
- The merge of the web application's branch into this one: the two have moved apart
  since this one was cut.
- Operations, the CI job and the guides (I11), then the reviews (I12).
- `benchmarks/bench_import.py` and `importdb/mysql.py` are over the 1000-line limit.
- Six tests of the import pool failed once in a run of the gates beside a heavy job
  and passed in every other run. Not investigated.

## Where the evidence is

Under `port_evidence/` of the benchmark results area, in `import_i0/` to
`import_i10/`; `import_i10/README.md` says how each file of the comparison, the golden
runs and the timings was made.
