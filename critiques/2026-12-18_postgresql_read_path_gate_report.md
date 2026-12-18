# PostgreSQL port, stage 1: gate report

Issue #352 asks whether PostgreSQL would serve OPUS better than MySQL. The probe
(`critiques/2026-12-16_postgresql_probe_report.md`) timed the two servers on the same
statements. rfrench then chose a staged port, read path first: make the web application
run on PostgreSQL as a second working brand, load it by copying a MySQL import, and
decide on the import only after the application runs end to end and its benchmark is
in. This is the report at that gate. The plan was
`plans/2026-12-17_postgresql_read_path_plan.md`, which also records every ruling taken
on the way.

The decision this report is for is rfrench's: whether to go on to the import.

Everything described here is on the local branch `pg-port`. Nothing has been pushed,
no pull request is open, and nothing has been posted to the issue.

## The short answer

- **It works.** The web application runs on PostgreSQL 19.0. The golden-response suite
  passes on both brands, the same tests with the same expected responses, and MySQL
  receives the statements it received before.
- **It is faster where the database does the work.** At complete scale, through the
  application, PostgreSQL answered the 20 scenarios that take MySQL half a second or
  more from a cold database in 22% to 76% of MySQL's time, median 53%: 49 s for all 20
  against MySQL's 90 s. With sixteen users each sending a new search of their own it
  completed 2.3 times as many requests a second.
- **Cached requests are equal**, as they should be: memcached answers them.
- **It is slower on a few requests, and two causes are known.** The bundle-id
  autocomplete takes 0.19 s against 0.04 s. One request of the fan-out with selections
  takes 6.6 s against 5.4 s. Each has a remedy in PostgreSQL-only code that was measured
  and not applied: the autocomplete's statement in a form that runs in 2 ms, and a
  refresh of the planner's statistics after a search is built, which takes the slow
  part of that request from 5.2 s to 0.3 s.
- **Answers differ only where rfrench has ruled it does not matter**: regular
  expression constructs PostgreSQL's engine lacks, and the order of some choices.
- **Recommendation: go on to the import**, after applying the two remedies.

## What was built

- **One SQL seam.** `opus_app.apps.tools.sql_dialect` holds a dialect for each brand,
  chosen from Django's connection. Everything in the application's SQL that depends on
  the brand is rendered there; `sql_builder` and `sql_text` render through it, and no
  view asks which brand it is on.
- **Text comparison and regular expressions.** `sql_text` compares text without regard
  to case on both brands. `icu_regex` turns an ICU regular expression, which is what
  MySQL runs, into PostgreSQL's syntax, or refuses it.
- **Connection and configuration.** `[database] brand` chooses the engine and the
  connection; the `postgresql` extra installs the driver.
- **The application's schema on PostgreSQL**, the application layout:
  `python -m benchmarks.brand_copy load-postgresql --application-layout` loads a dump of
  a MySQL import into it, and `verify` compares source, reload and copy column by
  column. The load fails, and repairs nothing, if a stored text value is not ASCII or a
  searched value ends in a space, because the layout's comparisons equal MySQL's only
  while that holds.
- **The integration suite on both brands.** The golden-response suite runs unchanged
  against either; `integration_tests/brand.py` holds what its own plumbing needs.
- **The web benchmark on both brands.** `bench_web --brand postgresql` and
  `compare --brands`.
- **The guides** describe the application on two brands.

The import pipeline is untouched: `opus_import` writes MySQL and refuses the PostgreSQL
brand.

Size, from `git diff --shortstat 1a3c2839..ce6fa6b9` (the probe branch's head to this
stage's final code commit): 112 files, 14,573 lines added and 2,556 removed. Of that
`src` is 21 files and 3,313 added; `benchmarks` 33 files and 4,859; the tests 36 files
and 5,544; `docs` 19 files and 717.

## Does it work

All at test scale unless a line says otherwise, and all at commit `ce6fa6b9`, the
last that changes code the application or the harness runs.

| Check | Result |
|---|---|
| Golden-response suite on MySQL | 1,625 passed |
| Golden-response suite on PostgreSQL, on a fresh copy | 1,625 passed, none skipped |
| Unit suite | 5,157 passed |
| Integration coverage on MySQL, CI's command | 100% (13,894 statements, 2,204 branches) |
| ruff, ruff format, mypy, Sphinx with warnings as errors | clean |
| Copy verified, test scale | 48 tables, 531 columns equal |
| Copy verified, complete scale (85.0 million rows) | 49 tables, 538 columns equal; every text value ASCII |

bandit, vulture, pyroma and PyMarkdown are clean at `ce6fa6b9`. codespell refused one
test's name there, which the next commit, `cbac9944`, renames; that commit changes
nothing else that runs. pip-audit fails on the scratch environment's own `pip` and on
nothing of this repository's. The import suite was not run: it needs its own MySQL
server and this stage does not touch the import.

**MySQL is unchanged.** The rule was that MySQL receives the statements it received
before, byte for byte. Three kinds of evidence:

- The unit tests that pin MySQL's SQL text pass unedited.
- Every statement MySQL received over the whole golden suite was captured at the probe
  branch's head and at this stage's code, and compared test by test. Of 1,265 tests,
  1,250 sent identical statements. The other 15 differ for reasons outside the
  application's code: the tests themselves changed in ten, one is new, and in four
  the parameters of an `IN` list come from a Python set whose order follows the
  process's hash seed, on both sides alike. That capture was taken one commit before
  the final one; the final commit changed a branch that only runs inside an outer
  transaction, which no caller opens, and the cart's comments.
- One MySQL error path had changed and was put back: a failure while reading or setting
  the lock wait propagates as it did.

**Two independent reviews and an external one.** Two fresh reviewers read the
application side, one the seam and the translator, one the views, settings and pruning.
Neither found a change to MySQL's SQL. They found three ways the translator accepted a
pattern and changed its meaning, a request that answered 200 on MySQL and 500 on
PostgreSQL, a unit suite that could not be collected without the PostgreSQL driver, and
smaller things; all are fixed. CodeRabbit then raised seventeen questions. One was a
real trap (a time limit used inside an outer transaction would have lost the caller's
result; no caller does that) and three were real gaps in the benchmark harness; those
are fixed. The rest were answered from evidence already gathered.

## The web benchmark

### What was run

`bench_web` served the same data from each brand: the complete-scale MySQL schema (85.0
million rows, 1.6 million observations) and its verified PostgreSQL copy in the
application layout. Six sessions ran one at a time, alternating MySQL and PostgreSQL,
three runs each, all on 2026-12-18 at commit `ce6fa6b9` with a clean checkout. Each
server ran in a memory scope of 24 GiB and was sized from the same 24 GB budget; the
application was the same four gunicorn workers of two threads. The one-minute load
average was between 0.66 and 1.32 when each session started.

Each scenario is measured in three states:

- **db-cold**: the search tables emptied, the database server restarted with nothing
  cached, the application restarted, memcached restarted.
- **app-cold**: the same without the database restart.
- **warm**: the same requests again, straight after. Memcached answers most of these;
  the database receives one primary-key read for a cached search, and up to a few dozen
  small reads for a page of results. This state measures the application, not the
  database.

A brand's figure is the median of its three sessions' medians. Two figures are **apart**
when the two brands' session ranges do not overlap.

One difference between the servers is part of what is measured: PostgreSQL may give one
statement two parallel workers beside its own process, which is its default, and MySQL
runs each statement on one thread.

### Results

Of the 348 timing figures the two brands share, 116 in each state:

| State | PostgreSQL faster, apart | PostgreSQL slower, apart | Not apart |
|---|---|---|---|
| db-cold | 68 | 9 | 39 |
| app-cold | 71 | 9 | 36 |
| warm | 6 | 11 | 99 |

Scenario wall times from a cold database, in seconds, for every scenario that takes
MySQL half a second or more:

| Scenario | MySQL | PostgreSQL | PostgreSQL / MySQL |
|---|---|---|---|
| search, no constraints | 4.34 | 2.73 | 0.63 |
| search, broad | 5.01 | 2.68 | 0.53 |
| search, target | 1.95 | 1.02 | 0.52 |
| search, complex | 2.42 | 1.25 | 0.52 |
| search, ring radius | 4.42 | 1.60 | 0.36 |
| search, ring opening angle | 4.72 | 1.84 | 0.39 |
| search, ring opening angle and year | 3.23 | 0.70 | 0.22 |
| search, surface geometry | 3.88 | 1.16 | 0.30 |
| re-sort, no constraints | 4.45 | 2.69 | 0.60 |
| re-sort, broad | 4.49 | 2.65 | 0.59 |
| re-sort, target | 1.34 | 0.82 | 0.61 |
| re-sort, complex | 0.87 | 0.45 | 0.52 |
| re-sort, ring radius | 3.26 | 1.23 | 0.38 |
| re-sort, surface geometry | 1.04 | 0.72 | 0.69 |
| fan-out, no constraints | 6.17 | 2.94 | 0.48 |
| fan-out, with selections | 15.82 | 11.95 | 0.76 |
| fan-out, complex | 7.84 | 3.50 | 0.45 |
| multiple-choice counts, broad | 4.78 | 3.63 | 0.76 |
| files, broad | 5.06 | 2.72 | 0.54 |
| previews, no constraints | 4.49 | 2.83 | 0.63 |

Every row is apart. The app-cold state gives the same picture: the same 20 scenarios
run in 33% to 92% of MySQL's time, median 59%.

Sixteen users at once, from a cold database:

| | MySQL | PostgreSQL |
|---|---|---|
| Each user a new search of their own: requests a second | 1.44 | 3.34 |
| The same: 95th-percentile request, seconds | 19.7 | 11.9 |
| All users the same new search: requests a second | 3.87 | 6.22 |
| The same: 95th-percentile request, seconds | 7.73 | 7.37 |

Requests for a page of a search already built take under 50 ms on both brands and
vary too much from session to session to tell the brands apart.

The largest memory the database server's scope reached was 13.5 GiB for MySQL and
11.6 GiB for PostgreSQL. A gunicorn worker's peak resident memory was 7% larger on
PostgreSQL, 123 MB against 116 MB.

### Where PostgreSQL is slower

Each of these is apart, and the first two have a known cause.

**The bundle-id autocomplete**: 0.19 s against 0.04 s for its two requests, in both
cold states; the longer prefix alone is 0.16 s against 0.02 s. The probe had found this
family 36 times slower; in the application layout it is five. What remains is the
shape of the statement. A search this large is not joined; the statement reads every
row of `obs_pds` whose bundle id contains the text, in the order of the `upper()`
index, and sorts them until it has 101 distinct values, which for `COISS_` is 362,000
rows. The table holds 985 distinct bundle ids. A form that steps from one distinct
value to the next through the same index and tests each value once returned the same
number of values in 1.6 ms where the application's form took 165 ms, both timed alone
on a clone of the complete copy. The application already uses a stepping form when the
partial text is a prefix or absent; this is the case where it may appear anywhere in
the value. The margin matters beyond speed: the statement has a time limit of half a
second, past which the application returns no choices.

**The fan-out's range endpoints, after a search is built**: 6.6 s against 5.4 s
db-cold, and 6.6 s against 4.9 s app-cold. The request builds the search without the
time range and then counts and bounds it. PostgreSQL's planner knows nothing about a
search built a moment ago: asked how many rows the new search holds, it expected one,
where the search held 1.38 million. For the count it then chose a nested loop that
reread the search's rows once for each of 94 candidate observations. On a clone of the
complete copy the count and the bounds together took 5.2 s as the build left the
statistics, and 0.3 s after `ANALYZE search_results`, which itself took 0.05 to 0.1 s.
PostgreSQL's background analysis repaired the estimate within about a minute here,
where two searches were the whole table. It runs once a tenth of a table has changed,
so on a server holding many searches one new search would not prompt it; what the
planner expects of a new search there was not measured. MySQL is not exposed in the
same way, because InnoDB estimates a key's rows from the index when it plans. Every
statement that joins a just-built search is planned from the same wrong estimate, so
this cause may also be behind the next item; that was not tested.

**Sixteen users sending the same new search**, app-cold only: the 95th-percentile
request took 7.5 s against 5.9 s, while PostgreSQL still completed more requests a
second. That fan-out includes the request above.

**Small requests**: the categories of one observation, 55 ms against 41 ms; the files
of one observation, 17 ms against 10 ms; two single page requests; and one
multiple-choice count by 3%. The statements themselves run in well under a millisecond
on PostgreSQL. The categories request sends 21 of them, and PostgreSQL spent 0.4 to
0.8 ms planning each of the three slowest, which is about the size of the difference.
The files request's difference was not traced further.

**Warm**: eleven figures. On single requests they are differences of about a
millisecond or less. Sixteen users on cached searches of their own completed 1,563
requests a second against 1,766, and with a shared cached search the 95th-percentile
request took 38 ms against 18 ms.

### What the benchmark does not show

- One machine, one dataset, PostgreSQL 19.0 and MySQL 8.0.46, each with the harness's
  settings. Neither server was tuned for this comparison beyond those.
- The PostgreSQL database was made by copying, so nothing here measures an import into
  PostgreSQL. The probe timed the bulk load alone.
- No run was long enough to show how PostgreSQL's search tables behave as searches are
  built and pruned over days, which is where its vacuum would matter.

## Where PostgreSQL answers differently from MySQL

rfrench ruled on 2026-12-18 that a difference only a meaningless request can reach, or
one that needs obscure characters the database does not hold, is of no concern. By that
ruling none of the following waits on a decision. They are listed so the record is
complete.

**Regular expressions.** PostgreSQL refuses, as an invalid pattern, constructs its
engine does not have or reads differently: possessive quantifiers, atomic groups,
`\p`-style property escapes, set operations inside brackets, most inline flags, bounds
above 255, and back references. Back references were refused deliberately: measured at
test scale, a pattern with them held a PostgreSQL backend for 12 s on one column and
past 60 s on another, where MySQL's own limit stops it in milliseconds. Look-ahead and
look-behind are kept and tested. Of the 142 patterns MySQL accepts in the evidence set,
PostgreSQL returns the same rows for 93 on an ASCII column and refuses 49; on a column
that is not ASCII, 92 and 50. None returns different rows and none errors.

Two classes of pattern go the other way. MySQL fails a pattern that backtracks past its
limit with an internal error; PostgreSQL answers it. And nested bounds that MySQL runs,
PostgreSQL rejects as too complex.

**Run time of a hostile pattern.** With back references refused, one family still runs
long on PostgreSQL: a large counted repeat of something that can match nothing, such as
`(.*){1,255}(.*){1,255}#`, took 12 to 15 s at test scale, and four such terms about a
minute. MySQL rejects these at once. Nothing in the code bounds this. PostgreSQL's own
documentation recommends a statement timeout where patterns come from outside, and that
is a server setting; see the decisions below.

**Order of the autocomplete's choices** on the two string-search columns that are not
ASCII on MySQL, measured at complete scale. MySQL orders them by Unicode weight and
PostgreSQL by upper-cased byte, so punctuation sorts differently. In `obs_pds.note`, 18
of 11,074 distinct values sit elsewhere; the first hundred choices are the same set for
every prefix tried, in a different order for two of them. In
`obs_mission_hubble.hst_pi_name`, one of 86 values sits elsewhere. Where the data holds
two spellings of a value that differ only in case, each brand returns one of them, and
not always the same one. On every ASCII column the order is MySQL's.

**The order of a multiple-choice field's choice ids** follows jsonb's comparison, which
is numeric, where MySQL's follows its JSON comparison. The same ids come back.

**Text a caller sends that is not ASCII**, to one of those two columns. MySQL matches
it without regard to accents; PostgreSQL folds it by a table that covers the same
characters as far as measured and marks the rest as unmatched. No stored value holds
such a character, so no search result changes.

## What the design rests on

**Stored text is ASCII.** At complete scale no value in any text column holds a
character outside ASCII and no searched value ends in a space. The application layout
is MySQL's comparison only while that holds. The copy checks it on every text column
and fails if it stops being true. If OPUS ever stores such text, the heavier design the
plan set aside comes back: twin columns holding MySQL's own comparison weights.

**The copy, not the import, makes the PostgreSQL database.** Until the import writes
PostgreSQL, a PostgreSQL OPUS is made by importing into MySQL and copying.

## Decisions that are rfrench's

1. **Whether to go on to the import**, which is what this gate is for. The
   recommendation is to go on. The stage's question was whether the application could
   run on PostgreSQL with MySQL's answers and without a cost in speed, and the answer
   is yes on both counts: the same tests pass, and the requests that make a visitor
   wait take about half as long. What argues for caution is not in the measurements.
   It is that the import is the larger piece of work, and that until it is done a
   PostgreSQL OPUS depends on a MySQL import and a copy.
2. **Whether to apply the two remedies first.** Recommended, before anything is
   published, since each removes a place where PostgreSQL is slower for a known
   reason. The autocomplete's is an extension of a form the dialect already has. The
   statistics refresh needs a design decision: `ANALYZE` waits for another `ANALYZE` of
   the same table, so a refresh after every build would queue under many simultaneous
   builds, and it may be better limited to large searches or given to a different
   mechanism. Both change PostgreSQL's statements only. The benchmark would be run
   again afterwards.
3. **A statement timeout for PostgreSQL.** A deployment would set `statement_timeout`
   on the application's role. The value is a service decision. Without one, the
   pattern family above can hold a backend for minutes.
4. **The oldest PostgreSQL to support.** Nothing in the repository states one. The
   layout needs nondeterministic ICU collations (PostgreSQL 12) and the integration
   suite's helper views need an option from PostgreSQL 15. Every run here was on 19.0.
5. **Whether serving from PostgreSQL is a supported deployment yet.** The installation
   guide on this branch describes how, because it describes the software as it is. If
   the answer is not yet, that passage should say so before the branch is published.
6. **Publishing.** Whether to push `pg-port`, open a pull request, and post these
   results to the issue.

Two smaller things. The help page and the API guide say a regular expression follows
ICU's syntax; under the ruling above they can stay, or gain a sentence. And a defect
that predates this work turned up: asking for the string choices of a numeric field
with a partial query returns an internal error on both brands. It is not fixed here and
no issue has been filed for it.

## What the import would need

`critiques/2026-12-16_postgresql_port_inventory.md`, sections 1 and 2, lists it
construct by construct, with the command that regenerates each set. This stage changes
that list in three ways.

- **The schema is decided.** The import would create the application layout: the two
  text classes and their collations, the `upper()` twin of each index on a searched
  column, `timestamptz`, `jsonb`, and the one multiple-choice column stored as an
  integer. `benchmarks/brand_copy` builds exactly that from a MySQL definition, so the
  type map and the index rules exist and are verified against data.
- **The guard moves into the import.** The check that stored text is ASCII belongs
  where the text is written.
- **The application no longer stands in the way.** It runs on the result.

What is unchanged is the size of the import's own work: its database layer is written
for one brand.

## Where the evidence is

- Result files are under the benchmark results root (`[results] root` in
  `benchmarks/scenarios/server.toml`); this stage's begin `2026-12-18_PR-PGport_`.
- Scripts, probe outputs and measurements that are not result files are under
  `port_evidence/` in the harness's working directory, one directory per step, each
  with the commands that made it. `fixes/` holds the reviews' verification: the pattern
  probes, the run-time tables, the order measurements, the statement captures and the
  query plans. `web_complete/` holds the complete-scale comparison, with every figure
  in `compare.md`, and its `slower/` the statements, plans and timings behind "Where
  PostgreSQL is slower".
- The copies' verification records are in each dump directory's `verified/`.
