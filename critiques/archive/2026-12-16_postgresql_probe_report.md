# PostgreSQL probe: report

Issue #352 asks whether PostgreSQL would serve OPUS better than MySQL. This is the
report of the probe planned in `plans/archive/2026-12-16_postgresql_probe_plan.md`: the same
rows on both servers, the web scenarios' statements timed on each, the bulk load timed
on each, and a list of what a port would have to change. It does not port anything.
The decision on whether to plan a port is rfrench's.

Every figure below comes from a result file under the benchmark results root
(`[results] root` in `benchmarks/scenarios/server.toml`). File names are given without
that directory. All complete-scale files begin `2026-12-17_PR-PGprobe_before_complete_`,
which is written `…_` below.

## The short answer

- **Reads.** With a warm server PostgreSQL 19.0 ran the four heavy scenario families
  (search, re-sort, fan-out, mult counts) in 15% to 56% of MySQL 8.0.46's time. From a
  cold start it ran three of the four in 25% to 56% and the re-sort in 107%. One small
  family, bundle-ID autocomplete, is 36 times slower on PostgreSQL, for a reason that is
  understood and has a known remedy.
- **Loads.** PostgreSQL loaded the 85.0 million rows and built the same indexes in 389 s.
  MySQL took 2,965 s. One run each.
- **Size.** The two are close: 34.0 GB on PostgreSQL against 31.2 GB on MySQL.
- **Rows.** Every one of the 454 compared statements returned the same rows on both
  servers. None errored, timed out or was left out of a total.
- **Text comparison.** A second PostgreSQL copy with a case- and accent-insensitive ICU
  collation ran the heavy families at the same speed as the byte-comparison copy. It
  made the autocomplete worse, to the point of one statement timing out.
- **Cost.** The port inventory stands as written. MySQL is named on 825 lines of 111
  files, and the largest risk is text semantics, not speed.

The probe measured the database alone, one client at a time. It did not run the import
pipeline or the Django application on PostgreSQL. What that leaves open is listed under
"What the probe does not show".

## What was run

- **Rows.** One MySQL import at complete scale: 1,627,081 observations from 985 bundles,
  49 tables, 85,013,374 rows (`…_mysql_c1.json`). The schema was dumped to row files once.
  Both servers were loaded from those files, so both hold the same rows in the same
  primary-key order. MySQL was timed on this reload, not on the schema the import built,
  so that neither server had a more compact layout than the other.
- **Statements.** The capture of the web scenarios: 883 statements in 96 blocks. 538 were
  translated and run (410 reads, 22 search builds, 22 locking reads, 84 writes). 345 were
  not replayed because they are session settings, transaction control or the capture's
  own bookkeeping. The translator refused none.
- **Servers.** Each in a systemd user scope with `MemoryMax` of 24 GiB and no swap.
  MySQL with a buffer pool of 18 GiB (75% of the budget) and `O_DIRECT`. PostgreSQL with
  6 GiB of shared buffers (25%), the rest of the 24 GiB available to it as page cache.
  Durability settings are on for both. Only one server ran during anything timed.
- **Sessions.** Three per server, alternating MySQL and PostgreSQL. Each session runs a
  cold pass (server restarted, caches emptied) and a warm pass. One more MySQL session
  ran on the import-built schema as a control, and three PostgreSQL sessions ran on the
  ICU copy.
- **Verification.** Before any session, each PostgreSQL copy was compared with the
  source schema and the MySQL reload: 49 tables and 538 columns equal by checksum, every
  key, foreign key and view present. The rows-logged copy, which no session ran on, was
  compared the same way after the sessions, with the same result.
- **Machine.** One workstation, idle apart from this work. The 1-minute load average
  each session recorded was between 1.05 and 1.89, except MySQL `g3` at 3.70.

## 1. Read performance

Times are medians in milliseconds: per session over a statement's executions, then over
the three sessions. A family adds up its blocks. "Apart" in the comparison means the two
servers' ranges of sessions do not overlap; it is "yes" for every family in both passes.
Source: `…_mysql_g1.json`, `g2`, `g3` and `…_postgresql_g1.json`, `g2`, `g3`.

### Warm pass

| Family | Statements | MySQL | PostgreSQL | PostgreSQL / MySQL | Parallel query off / MySQL |
|---|---|---|---|---|---|
| search | 60 | 17,280 | 9,209 | 0.533 | 0.539 |
| resort | 70 | 14,480 | 8,135 | 0.562 | 0.558 |
| fanout | 115 | 18,160 | 6,512 | 0.359 | 0.448 |
| mults | 20 | 4,453 | 677 | 0.152 | 0.277 |
| pages | 113 | 36.45 | 17.84 | 0.489 | 0.449 |
| previews | 35 | 15.75 | 6.378 | 0.405 | 0.483 |
| files | 8 | 9.578 | 6.286 | 0.656 | 0.669 |
| widget | 5 | 3.01 | 0.4204 | 0.140 | 0.161 |
| categories | 21 | 0.9193 | 1.672 | 1.82 | 2.04 |
| autocomplete | 7 | 3.601 | 129.9 | 36.1 | 62.6 |

Session-to-session spread was at most 2.3% on the four heavy families for both servers.

### Cold pass

| Family | MySQL | PostgreSQL | PostgreSQL / MySQL |
|---|---|---|---|
| search | 22,400 | 12,560 | 0.561 |
| resort | 17,650 | 18,930 | 1.07 |
| fanout | 24,590 | 11,590 | 0.471 |
| mults | 5,480 | 1,379 | 0.252 |
| pages | 856.1 | 496.1 | 0.580 |
| previews | 175.5 | 120.3 | 0.686 |
| files | 46.35 | 38.83 | 0.838 |
| widget | 18.01 | 13.66 | 0.759 |
| categories | 29.09 | 41.26 | 1.42 |
| autocomplete | 52.06 | 176.9 | 3.40 |

MySQL's cold search figure had the widest spread, 18.6%.

### What the tables say

- **The lead on heavy work is not parallel query alone.** With
  `max_parallel_workers_per_gather = 0`, search and resort are unchanged. Fan-out goes
  from 0.359 to 0.448 and mult counts from 0.152 to 0.277, so those two owe part of their
  lead to parallel plans, which one client on an idle machine flatters.
- **`random_page_cost = 1.1` changed nothing worth reporting.** Every family is within 7%
  of the baseline except previews (0.364 against 0.405) and widget (0.122 against 0.140),
  both of which take a few milliseconds in all.
- **The cold re-sort is PostgreSQL's one loss on heavy work.** `resort.broad/resorted` and
  `resort.empty/resorted` take about 6.8 s cold against MySQL's 4.5 s, and about 2.5 s
  warm against 4.4 s. The probe did not look into why.
- **Autocomplete.** The statement is
  `SELECT DISTINCT bundle_id FROM obs_pds WHERE bundle_id LIKE '%…%' ORDER BY bundle_id LIMIT 101`.
  `obs_pds` has 1.6 million rows and about a thousand distinct bundle IDs. MySQL's
  recorded plan is a range access that examines 344 rows. PostgreSQL's is a parallel
  index-only scan of the whole `bundle_id` index followed by a grouping, 65.8 ms of
  execution. PostgreSQL has no plan that steps from one distinct value to the next for
  `DISTINCT`. A port would rewrite this one query, as a recursive step through the index
  or as a lookup against the table of bundles.
- **Categories** is 0.75 ms slower over 21 statements. It is in the table for
  completeness.
- **A new connection costs more on PostgreSQL:** 2.13 ms against 0.17 ms. It matters only
  where the application opens connections often.

### The same servers on a schema the import built

One MySQL session ran on the import-built schema (`…_mysql_g1source.json`). Warm, the
heavy families are within 6% of the reload's figures. Cold, they are 22% to 37% slower
(search 1.35, resort 1.29, fan-out 1.37, mults 1.22). So the warm comparison holds for a
database as the import leaves it, and the cold comparison above is kinder to MySQL than
a production database would be. It is one session, so those cold percentages have no
spread behind them. The import was run with six importers; a schema built by one
importer may be laid out differently.

### Text comparison: byte order against a linguistic collation

The main PostgreSQL copy compares text by byte value (`COLLATE "C"`), which is cheaper
than MySQL's case- and accent-insensitive collations. A reviewer asked what that choice
is worth. The second copy gives every text column a nondeterministic ICU collation
(`und-u-ks-level1`), which ignores case and accents as MySQL does. Its sessions are
`…_postgresql_g1icu.json`, `g2icu`, `g3icu`.

Twelve search builds number their rows in a different order on the ICU copy, so the
comparison leaves them out of its family totals. The figures below are therefore whole
blocks, taken from each session's block wall times, so that all three columns cover the
same statements.

| Family (warm) | MySQL | PostgreSQL bytes | PostgreSQL ICU | ICU / bytes |
|---|---|---|---|---|
| search | 17,250 | 9,196 | 9,231 | 1.00 |
| resort | 14,430 | 8,063 | 8,157 | 1.01 |
| fanout | 18,140 | 6,519 | 6,521 | 1.00 |
| mults | 4,448 | 672.1 | 660.2 | 0.98 |
| pages | 35.9 | 17.73 | 16.94 | 0.96 |
| previews | 15.56 | 6.336 | 5.978 | 0.94 |
| files | 9.563 | 6.286 | 6.512 | 1.04 |
| widget | 3.01 | 0.4204 | 0.4567 | 1.09 |
| categories | 0.9193 | 1.672 | 1.596 | 0.95 |
| autocomplete | 3.597 | 128.6 | 680.2 | 5.29 |

- The collation costs nothing measurable on the heavy families, warm or cold (cold:
  search 1.02, resort 1.01, fan-out 1.01, mults 1.05).
- Cold, the small families are slower with ICU: pages 1.18, previews 1.24, files 1.29,
  widget 1.47. Its indexes are 17% larger.
- Autocomplete is 5.3 times slower again, and `autocomplete.bundleid/prefix_6#1` hit the
  application's own 500 ms limit on every execution in every session. MySQL answers it
  in 0.43 ms. The view answers a timeout of that query with no suggestions.
- PostgreSQL 19 refuses `ILIKE` and regular-expression matching on a nondeterministic
  collation. The capture has neither, but the application's regular-expression searches
  would meet this.

## 2. Load performance

The same row files loaded into an empty schema, then the same indexes built, with each
index build given the sort memory and thread count the import's own rule gives it. This
stands in for the import's database work. One run each.

| Load | Total (s) | Rows | Indexes | Foreign keys | Settle | Result file |
|---|---|---|---|---|---|---|
| MySQL | 2,965 | 917 | 2,038 | 0.3 | 7 | `…_mysql_f1.json` |
| PostgreSQL | 389 | 110 | 121 | 56 | 102 | `…_postgresql_f1.json` |
| PostgreSQL, rows logged | 420 | 143 | 123 | 53 | 101 | `…_postgresql_f1logged.json` |
| PostgreSQL, ICU collation | 373 | 106 | 112 | 54 | 101 | `…_postgresql_f1icu.json` |

PostgreSQL's index column adds its `upper()` twin indexes (under 2 s). Its foreign-key
column is the validation.

- **PostgreSQL's fast path.** A table created and filled in one transaction, on a server
  with `wal_level = minimal`, is not written to the write-ahead log. A server that
  replicates or archives cannot use that path, so the load was also timed with every row
  logged. That cost 31 s more and raised the log written from 68.0 GB to 101.1 GB.
- **The log is large either way.** Of the 68.0 GB on the fast path, the index, foreign-key
  and settle phases wrote 21.0, 21.7 and 22.6 GB. The likely cause is whole-page images
  written as pages are first touched after a checkpoint, with data checksums on. That
  was not verified.
- **MySQL's reload was held back by its redo log.** The error log has 71 warnings that
  threads could not reserve redo space during the completed reload. The redo capacity
  (14 GiB) and I/O capacity are the harness's standing settings, sized by its documented
  rules. A larger redo log would shorten the row phase by an amount the probe did not
  measure. The index phase alone is 2,038 s against PostgreSQL's 121 s.
- **MySQL's reload did not fit the 24 GiB limit.** In its scope it was killed by the
  kernel at the limit during an index build. The buffer pool is 75% of the budget and
  the import's rule gives an index build up to a quarter of the buffer pool as sort
  memory, which together with the server's own overhead is more than the budget. The
  reload was then timed without the limit, where the server peaked at 25.2 GiB resident.
  PostgreSQL's loads ran inside the limit. So the load comparison gives MySQL more
  memory than PostgreSQL.
- **The ICU load was not slower** than the byte-comparison one. With one run each, a
  16 s difference shows nothing either way.

## 3. Size

| | Data | Indexes | `upper()` twin indexes | Total |
|---|---|---|---|---|
| MySQL reload | 21.84 GB | 9.35 GB | - | 31.19 GB |
| PostgreSQL | 22.80 GB | 11.09 GB | 0.16 GB | 34.05 GB |
| PostgreSQL, ICU collation | 22.80 GB | 13.01 GB | 0.31 GB | 36.13 GB |

The two servers count index space differently: InnoDB stores a table's rows in its
primary key, so that index is in MySQL's data figure, while PostgreSQL's primary-key
indexes are in its index figure. The totals are the comparable numbers. On disk the
import-built MySQL schema is 32 GB and its reload 30 GB.

## 4. Correctness risk

- **Rows.** Of the 454 statements compared on the main copy, 439 returned equal rows in
  equal order and 15 returned equal rows whose order the statement does not fix. None
  differed.
- **The 15.** Twelve have no `ORDER BY`. Three are the menu query that reads several
  categories sorted by `disp_order` alone; rows of different categories can share a
  value, and the view regroups them by category. Within a category no two displayed
  rows share a `disp_order`, at test scale or at complete scale, so the menus come out
  the same. No change is needed.
- **Sort order.** rfrench ruled on 2026-12-17 that a port's sort order need not match
  MySQL's exactly as long as it makes sense. The twelve builds that differ on the ICU
  copy sort by `opus_id`, where ICU puts `_` before digits and MySQL's ASCII collation
  puts it after. That is a sensible order, so it is not a defect.
- **What the translation had to do** to get equal rows, which is what a port would have
  to do or decide against. Counted in statements of the capture: state where NULLs sort
  in 78, spell float literals as doubles in 14, turn a `LIKE` comparison into an
  `upper()` form in 2 and a text sort in 2 (each backed by a twin index), and replace
  the `MAX_EXECUTION_TIME` hint with a statement timeout in 2.
- **Text columns.** 35 text columns hold values whose byte order differs from MySQL's
  order; for 6 of them upper-casing restores it. Eleven more are in empty tables and
  could not be measured.
- **What the capture does not exercise.** The inventory marks regular-expression
  searches, the first element of a JSON list, longitude arithmetic, ORM string lookups,
  `real` range bounds and enum comparisons as risks to how a search is computed. The
  web scenarios issue none of the first four, so the probe has nothing to say about
  them beyond the inventory.

## 5. Cost of a port

`critiques/archive/2026-12-16_postgresql_port_inventory.md` is the list: every MySQL-specific
construct, the command that regenerates each set, its PostgreSQL equivalent, and
whether it is mechanical, a design decision or a risk to how a search is computed. The
probe changes four things in it.

- **Text semantics is settled enough to design from.** No single collation reproduces
  MySQL everywhere, and with the sort-order ruling none has to. Byte comparison on the
  ASCII identifier columns, with case-insensitive matching where a search needs it, is
  as fast as anything measured and keeps `ILIKE` and regular expressions available. A
  nondeterministic collation costs nothing on heavy work but takes those away and
  breaks the autocomplete.
- **The autocomplete query needs a rewrite** whichever collation is chosen. The
  inventory lists it as mechanical; it is mechanical, and it is required.
- **NULL placement becomes a choice.** The probe placed NULLs where MySQL does so the
  rows could be checked. A port may leave PostgreSQL's default where that reads well.
- **The translation rules exist and are tested.** `benchmarks/pg_dialect` turns the
  capture's statements into PostgreSQL with no refusals. It is a benchmark tool, not
  the port, but it shows the read path's SQL has no construct without an equivalent.

The size of the work is unchanged: the import's database layer, the web application's
SQL builder, the three test suites and their goldens, and the harness.

## What the probe does not show

- **The import pipeline on PostgreSQL.** Only the bulk load and the index builds were
  timed. The pipeline's Python, staging, table swaps and generations were not run.
- **The web application end to end.** Statements were timed at the database. Django, the
  cache and the per-search bookkeeping were not run against PostgreSQL.
- **Concurrent load.** One client at a time. Parallel plans, which help fan-out and mult
  counts here, compete for cores under many users.
- **Operations.** Backup, upgrade, replication and monitoring were not exercised.
- **Robustness**, which the issue also asks about, beyond two observations: MySQL
  configured by the harness's rules needs more than its budget during index builds,
  and PostgreSQL in its scope stays inside the limit because the kernel reclaims its
  page cache.
- **Cache sizes differ inside the equal limit.** MySQL caches in an 18 GiB buffer pool.
  PostgreSQL has 6 GiB of shared buffers and the rest as page cache. The sessions' peaks
  were 10.0 GiB for MySQL and 9.0 GiB for PostgreSQL, so neither was short of memory.
- **MySQL's times include no fetch split.** Its driver buffers rows inside the execute
  call, so the share of time spent fetching is not comparable.
- **Single runs.** Each load was run once. The control session on the import-built
  schema is one session.
- **Versions.** MySQL 8.0.46 against PostgreSQL 19.0. A newer MySQL was not measured.

## Recommendation

The numbers support planning a port. They do not by themselves support switching: the
parts not measured are the import and the application end to end, and those are where
a port's cost lies.

Three ways to go on, for rfrench to choose between:

1. **Plan a staged port.** PostgreSQL as a second working brand, read path first: the
   web application's SQL builder and Django settings, with the integration suite's
   goldens as the check, loaded from a MySQL import through the copy this probe built.
   Decide on the import only after the application runs end to end on PostgreSQL and
   its benchmark is in. This is the option the evidence best supports, because it
   answers the largest open question at the smallest cost.
2. **Plan the full port now.** Import and application together. It reaches a working
   system sooner if the decision to switch is already made; it commits the import work
   before the application result is known.
3. **Stop here.** Record the results on the issue and keep MySQL. The port is large,
   and nothing measured here says MySQL is failing at the work.

Whichever is chosen, two findings are worth acting on for MySQL as it is: its index
builds need more memory than the harness's budget rule allows for, and its reload is
throttled by the redo log at the current capacity.

## Where the evidence is

- Comparison tables: `python -m benchmarks.brand_probe compare` over the session files
  named in each section regenerates them.
- Loads: `…_mysql_f1.json`, `…_postgresql_f1.json`, `…_postgresql_f1logged.json`,
  `…_postgresql_f1icu.json`.
- Sessions: `…_mysql_g1.json` to `g3`, `…_postgresql_g1.json` to `g3`,
  `…_mysql_g1source.json`, `…_postgresql_g1icu.json` to `g3icu`.
- Method and commands: "Comparing MySQL with PostgreSQL" in
  `docs/dev_guide_benchmarks.rst`.
- Test-scale runs of the same method, used to check it before the complete-scale run:
  the `2026-12-16_PR-PGprobe_before_test_` files.
