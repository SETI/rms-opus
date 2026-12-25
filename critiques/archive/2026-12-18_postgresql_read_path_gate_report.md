# PostgreSQL port, stage 1: gate report

Issue #352 asks whether PostgreSQL would serve OPUS better than MySQL. The probe
(`critiques/archive/2026-12-16_postgresql_probe_report.md`) timed the two servers on the same
statements. rfrench then chose a staged port, read path first: make the web application
run on PostgreSQL as a second working brand, load it by copying a MySQL import, and
decide on the import only after the application runs end to end and its benchmark is
in. This is the report at that gate. The plan was
`plans/archive/2026-12-17_postgresql_read_path_plan.md`, which also records every ruling taken
on the way.

The decision this report is for is rfrench's: whether to go on to the import.

Everything described here was on the local branch `pg-port` when the report was
written: nothing had been pushed, no pull request was open, and nothing had been posted
to the issue. "After the gate", at the end, records rfrench's decisions and what was
done on them.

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

`critiques/archive/2026-12-16_postgresql_port_inventory.md`, sections 1 and 2, lists it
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

## After the gate

rfrench read this report on 2026-12-18 and decided:

- go on to the import;
- apply the two remedies first;
- the oldest PostgreSQL to support is the one Ubuntu 24.04 installs, and serving from
  PostgreSQL is supported if it works;
- review the work with the CodeRabbit command line and an astra review, then open pull
  requests of at most 100 files each.

The statement timeout was left to the installation: the installation guide now says to
set one on the application's account, and why. What follows was done the same day. The
figures in this section are single statements timed on the complete-scale copy while
another session's jobs ran, each pair taken together; they show the size of a change,
and are not sessions of the web benchmark.

### PostgreSQL 16

Ubuntu 24.04's package is PostgreSQL 16.16. On that build, at test scale, the
application layout loads and verifies, and the golden suite gives the same count of
passes as on 19.0. The application's SQL needed no change. Three other things did: the
copy tool read a `pg_collation` column that PostgreSQL 17 renamed; one test matched a
session key with `LIKE`, which PostgreSQL before 18 refuses on a nondeterministic
collation; and the harness now asks `initdb` for data checksums, its default only from
18. The application itself never matches a pattern against a column of the ICU
collation: patterns go to the `"C"` columns. The harness can now run a second
PostgreSQL installation beside the first, and `compare --brands` tells two versions
apart.

### The string choices

The remedy described above, stepping through a column's distinct values and testing
each once, costs one index probe for every distinct value, so on a column with about as
many values as rows it would be several times slower than reading the rows. The
statement now steps at most 4,000 times, and when that does not exhaust the column it
reads the rows as before, in the same statement. Medians of five, in milliseconds,
before and after:

| Column (distinct values) | Common text | Rare text | Text nothing holds |
|---|---|---|---|
| Bundle id (985) | 13 to 3.3 | 100 to 3.3 | 71 to 6.7 |
| Activity name (2,690) | 23 to 7.0 | 38 to 11 | 168 to 6.7 |
| Observation name (35,550) | 1.2 to 9.2 | 43 to 56 | 177 to 187 |
| Note (11,062) | 26 to 35 | 103 to 117 | 72 to 87 |
| Product id (1.35 million) | 132 to 147 | 53 to 65 | 200 to 210 |

The first two columns are under the cap and gain; the others pay 9 to 15 ms for the
steps before their rows are read.

Measuring this turned up a defect in the stepping the application already had for a
prefix and for no text at all. Four string fields have no index on either brand: the
surface geometry target list, the Cassini sequence id, and the Galileo SSI and Voyager
ISS image ids. On those each step read the whole table. A "begins with" request took
0.07 to 1.1 s and a request with no text 0.2 s to more than 10 s, and past the
half-second limit the application returns no choices. Stepping is now used only where
the catalog shows an index that leads with `upper()` of the column in the order the
statement reads, which the application asks once per process. On those four fields
"begins with" now takes 1.3 to 57 ms and a request with no text 2.4 to 155 ms; the
choices with no text were checked equal to MySQL's. A second fault was in the first step on a column that may be NULL,
which read every NULL entry of the index before the first value: 40 ms on the note
column, where 866,000 of 1.63 million rows are NULL, and 0.04 ms now.

### The planner's statistics after a build

After the transaction that stores a search of 50,000 rows or more has committed, the
application has PostgreSQL analyze `search_results.search_id`. The range-endpoints
request over a search just built, before and after that refresh, with the refresh's
own time:

| Rows in the search | Request before | Request after | Refresh |
|---|---|---|---|
| 13,886 | 60 ms | 38 ms | 7 ms |
| 183,980 | 738 ms | 70 ms | 13 ms |
| 443,177 | 1,770 ms | 101 ms | 18 ms |
| 1,377,656 | 4,678 ms | 162 ms | 37 ms |

With 27 million rows already in the table the refresh took 72 to 93 ms. Below about
25,000 rows the request gains less than the refresh costs there, which is why small
searches are left alone.

`ANALYZE` waits for another `ANALYZE` or a vacuum of the same table. The refresh waits
200 ms and then gives up without failing the request, and that limit is deliberately
under the server's deadlock check of one second: a session that waits that long for an
autovacuum worker makes the worker cancel itself, and a refresh after every large build
could then keep the table from ever being vacuumed. When sixteen searches of 1.38
million rows were built at once, nine refreshes ran and seven gave up, no request
failed, and afterwards the planner's expectation for every one of the sixteen was
within about 7% of its true size, because the last refresh to run samples the rows of
all of them.

PostgreSQL 16 lets only a table's owner, the database's owner or a superuser analyze
it. Any other account gets a warning and no refresh, so the installation guide asks
that the application's account own the tables.

### The reviews

The CodeRabbit command line and an astra review each read the work in its two halves,
the benchmark tooling and the application. What they found that was true and was
fixed:

- A string-choices request with two "begins with" clauses on one field built the
  stepping statement's condition as `... AND (first) OR (second)`, so the second
  alternative let a step return the value before it: 40 choices came back for bundle
  ids beginning `co` or `vg`, 12 of them distinct, where MySQL gives 17. The
  conditions and the match are now each in parentheses in every PostgreSQL statement
  of the choices.
- A pattern beginning `(?-i)` is matched with case told apart, and the stepping tested
  it on one spelling of each value. Such a pattern now reads the rows.
- The memcached key prefix held the schema's name as written, and a PostgreSQL schema
  may be named with a space, which memcached refuses in a key. A database or schema
  name longer than the 63 bytes PostgreSQL keeps is now refused by the configuration
  loader, since the server would cut it short without an error and could reach
  another schema.
- A bound of thousands of digits in a pattern answered with a server error instead of
  being refused.
- In the harness: a connection could be sent to another server by a libpq environment
  variable before it dropped or replaced a schema, so every connection now ignores
  those variables and checks the data directory of the server that answered;
  `load-postgresql --replace` could destroy the rows an interrupted web run had saved;
  a probe could time a copy other than the one verified; the copy's checksum rounded a
  decimal of more than 28 digits; and a file of results could mix runs made under a
  memory limit with runs made without one.

What they found that was true and was left, under a ruling already given: between two
values that differ only in case, a second sort field does not decide the order, since
the exact spelling does.

CodeRabbit then reviewed both pull requests on GitHub. On the benchmark tooling its
findings and what was done with each are in that pull request's description. On the
application:

- A session id written by hand into `__sessionid` in two spellings made two carts' rows
  on PostgreSQL, where MySQL keeps one: a later "remove range to the recycle bin" over
  both failed, and `prune` could delete a row as orphaned while its session lived. Two
  earlier reviews had found the first two effects and they were left as reachable only
  by a meaningless request. With the third it was fixed at the root: on PostgreSQL the
  override is put in one spelling, without trailing spaces and with its letters in lower
  case, where the request's session id is read. Django's own keys are already in that
  spelling.
- The stepping statements for no text and for a prefix took their rows from a recursive
  query with no `ORDER BY`. They now number their steps, stop at the limit and order by
  the step. At test scale the pages read are the same, give or take the one probe a
  nullable column's NULL row costs.
- The memcached key prefix had no bound on its length. On PostgreSQL it is now a
  digest of the database and schema names, as long as the longest MySQL schema name.
- A NUL character in search text answered with a server error on PostgreSQL. It now
  matches as it does on MySQL.
- `$` and `\Z` matched between a carriage return and a line feed, and a quantifier
  after a `(?#...)` comment was refused. Both now follow MySQL. The evidence set's
  verdicts are unchanged.
- The installation guide now says to clear the cache and restart the workers when the
  data under a PostgreSQL installation is replaced.

Left: exact PostgreSQL SQL text in the integration tests of the search builder, where
the parameters are compared on both brands, the unit tests pin PostgreSQL's text and
the golden suite pins the results.

### The second benchmark

The complete-scale web benchmark was run again on the night of 2026-12-18, on the code
with the two remedies and the reviews' fixes (commit `97c68344`): three sessions each
on MySQL 8.0.46, PostgreSQL 19.0 and PostgreSQL 16.16 as Ubuntu packages it (JIT on),
one after another in that order three times over, three runs a session. Both copies
were verified again with the final harness code first. Each session started with the
1-minute load average at 1.87 or below; the other work on the machine was held to
light jobs for the night. Every session ended with status 0.

A figure below is the median of the three sessions' medians. Two servers are called
apart on a metric when their three session medians do not overlap. With three
sessions a side that happens by chance about one time in ten between identical
servers: MySQL against its own first benchmark is apart on 40 of 348 timing metrics.
So a large difference with a tight spread is real, and a small one on a request of a
few milliseconds is not evidence of anything.

Timing metrics by pass, as faster / slower / not apart:

| Pass | Metrics | 19.0 against MySQL | 16.16 against MySQL | 16.16 against 19.0 |
| --- | --- | --- | --- | --- |
| Requests, database cold | 82 | 50 / 5 / 27 | 48 / 5 / 29 | 6 / 31 / 45 |
| Requests, application cold | 82 | 47 / 7 / 28 | 47 / 6 / 29 | 4 / 27 / 51 |
| Requests, warm | 82 | 6 / 6 / 70 | 4 / 4 / 74 | 2 / 5 / 75 |
| Scenarios, database cold | 34 | 27 / 2 / 5 | 26 / 2 / 6 | 2 / 15 / 17 |
| Scenarios, application cold | 34 | 27 / 2 / 5 | 25 / 3 / 6 | 0 / 13 / 21 |
| Scenarios, warm | 34 | 3 / 4 / 27 | 2 / 4 / 28 | 1 / 1 / 32 |

Some scenarios with the database cold, in seconds unless marked:

| Scenario | MySQL | 19.0 | 16.16 |
| --- | --- | --- | --- |
| Fanout, selected search | 15.86 | 5.726 | 5.949 |
| Fanout, complex search | 7.882 | 3.354 | 4.472 |
| Mults, broad | 4.761 | 0.7003 | 0.9134 |
| Search, broad | 5.026 | 2.703 | 2.72 |
| Search, ring opening by year | 3.223 | 0.7215 | 1.358 |
| Search, surface geometry | 3.916 | 1.195 | 1.778 |
| Concurrency, shared search, requests a second | 3.944 | 14.43 | 13.69 |
| Concurrency, distinct searches, 95th percentile | 19.79 | 12.15 | 12.25 |
| Autocomplete, bundle id | 0.05153 | 0.1132 | 0.1187 |
| Categories | 0.04042 | 0.05694 | 0.05877 |

The peak memory of a run's server was 13.3 to 13.5 GiB for MySQL, 11.4 to 11.9 GiB
for 19.0 and 9.8 to 10.5 GiB for 16.16, each under a 24 GiB limit.

**The statistics refresh did what it was for.** On 19.0 the broad mults scenario went
from 3.629 s in the first benchmark to 0.7003 s, each mults request in it from about
0.8 s to about 0.15 s, the selected fanout from 11.95 s to 5.726 s, and the shared
concurrency from 6.2 to 14.4 requests a second.

**The string choices are better, and the benchmark's two requests showed something
else.** The scenario's second request went from 0.1602 s to 0.008386 s, below
MySQL's 0.0217 s, and its first from 0.03386 s to 0.1056 s, above MySQL's 0.02861 s.
The two are not prefixes: with no `qtype` each is a contains search. As measured, a
contains search stepped through every distinct value of the column up to the cap
whatever it matched, here all 985 bundle ids, and whichever request came first after
a cold start read those index and table pages from disk, about 95 ms of it;
reversing the two requests moved the cost to the other. The stepping has since been
changed to stop when it has found as many matching values as were asked for. Measured
through the application on a server with a quarter of the benchmark's memory, cold,
the pair in the benchmark's order went from 94.3 and 3.9 ms to 14.6 and 34.7 ms, and
in the other order from 102.4 and 6.0 ms to 43.3 and 1.7 ms; the choices returned
were the same for all 53 requests compared. That change has not been through the
benchmark.

**Still slower than MySQL by more than the spread**, as in the first benchmark and on
both versions: the categories request (1.4 to 1.8 times), one files request (0.0105 s
against 0.0184 s) and the menu of the complex fanout (about 1.2 to 1.4 times). All are
tens of milliseconds.

**PostgreSQL 16.16 against 19.0.** Warm they are not apart. Cold, 16.16 is slower on
the long searches and on the mults aggregations, by 1.2 to 1.9 times; against MySQL
it is faster on 48 of the 82 requests with the database cold and slower on 5. Three more sessions on 16.16 with
JIT off, run after the nine, show that JIT is not why: of the 92 metrics on which
16.16 was slower than 19.0 by more than the spread, 77 are unchanged with JIT off, 8
close by 1 to 8 percent and stay well slower, and 4 close up, which is fewer than
chance gives. So there is no setting to recommend; the difference is the version.

**What this benchmark does not show.** It is one machine and one night. The last
change to the string choices was made after it. The harness compares two servers at
a time, so the three-way tables are built from its figures by a script kept with the
evidence.

The evidence for this section is under `port_evidence/` in `remedies/`, `pg16/`,
`web_complete2/` (the sessions, the comparisons and the JIT sessions) and `prefix2/`
(the string choices after the benchmark).
