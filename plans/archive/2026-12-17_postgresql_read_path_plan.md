# PostgreSQL port, stage 1: the web application's read path

rfrench chose on 2026-12-17, from the three options at the end of
`critiques/archive/2026-12-16_postgresql_probe_report.md`, the staged port: PostgreSQL as a
second working brand, read path first, with the decision on the import taken only after
the web application runs end to end on PostgreSQL.

This plan covers that first stage and stops at its gate. It does not plan the import.

## What stage 1 delivers

1. The Django web application runs against PostgreSQL when `[database] brand` says
   `PostgreSQL`, for every request the application serves, reads and writes alike. The
   cart, the search build and the pruning job write, and they are part of the
   application.
2. The database it runs against is a copy of a MySQL import, made by a tool this stage
   hardens from the probe's `benchmarks/brand_copy`. The import pipeline still writes
   MySQL only.
3. The golden-response API suite passes against that copy, apart from a reviewed list of
   accepted differences.
4. The web benchmark runs end to end on both brands, and a gate report sets the two
   side by side.

## What stage 1 does not do

- The import pipeline on PostgreSQL. `opus_import` keeps refusing the brand.
- Deployment, backup, monitoring or any production change.
- Any change to what the application does on MySQL.

## Rules every step follows

- **MySQL is untouched.** On MySQL the application emits the SQL it emits today, byte
  for byte. The existing unit tests and the integration suite's pinned SQL text pass
  unchanged, and that is the check.
- **A search is computed the same way.** On PostgreSQL every search returns the rows it
  returns on MySQL. Where the two cannot agree the difference is listed, with its
  cause, for rfrench to accept or refuse. Sort order may differ where the order still
  makes sense (rfrench, 2026-12-17); which rows match may not.
- **The public API is preserved**, as `docs/dev_guide_conventions.rst` requires.
- **One seam, no shims.** Brand-specific SQL lives behind one dialect object. No view
  tests the brand itself.
- **Measured or not said.** The gate report's figures come from result files.
- **The machine is shared.** The benchmark guide's idle rule applies to timed runs, and
  a job that needs more than about 30 GB runs in its own memory scope with rfrench's
  word. `bench_import` starts its own database server, so it is started inside such a
  scope, never through the shared slice.
- **Nothing is pushed, opened or posted without rfrench's word.** Work is committed
  locally on a branch off the probe's.

## Decisions

The orchestrator rules on these. Each is settled by the step named, on evidence, before
code depends on it.

### D1. The driver and the Django backend

`django.db.backends.postgresql` with psycopg 3, which the benchmark extra already
installs. Step R1 confirms what the inventory left unverified: how psycopg 3 binds a
tuple for `IN`, what a `jsonb` column returns from a raw cursor, and what `nextset()`
does. psycopg moves from the benchmark extra to an optional `postgresql` extra of the
distribution.

### D2. Text semantics

The probe measured the two ends. Byte comparison (`COLLATE "C"`) is fast everywhere and
keeps `ILIKE` and regular expressions. A nondeterministic ICU collation matches MySQL's
case- and accent-insensitive equality and costs nothing on heavy work, but PostgreSQL
refuses `ILIKE` and regular expressions on it and the autocomplete times out.

The design to prototype in R2, column class by column class:

- **ASCII identifier columns** (the `field_charset: ascii` columns, which include 16 of
  the 18 string-search columns): `COLLATE "C"`. Equality and sorting that MySQL folds by
  case go through `upper()` with an expression index. Pattern and regular-expression
  searches use the case-insensitive operators.
- **Text in the small metadata tables** (`param_info`, `mult`, `mult_group`,
  `table_names`, `definitions` and the like), which the application looks up by equality
  and sorts for menus: a nondeterministic ICU collation, so that `slug = 'OPUSID'` still
  finds `opusid`. No pattern search runs on these.
- **The two string-search columns that are not ASCII** (`obs_pds.note`,
  `obs_mission_hubble.hst_pi_name`): MySQL matches these without regard to accents, and
  byte comparison would not. R2 measures the candidates (an accent-folded twin column,
  the `unaccent` extension) against what MySQL returns and the orchestrator picks one.
  If none reproduces MySQL's matches, that is an item for the accepted-differences list.

`is_ascii_column` reads `db_collation='ascii_general_ci'` from the models today. It gets
a marker that means the same on both brands.

### D3. Regular expressions

The help page promises ICU syntax and PostgreSQL's engine is not ICU. R2 lists which
ICU constructs the application's validator accepts that PostgreSQL reads differently
(`\b`, possessive quantifiers, `\p{...}`), and the orchestrator chooses between
translating the pattern, refusing the constructs that cannot be translated with the
existing error response, or both. No pattern may silently mean something else.

### D4. Optimizer hints

`STRAIGHT_JOIN` and `IGNORE INDEX FOR GROUP BY` have no PostgreSQL form without an
extension. They are dropped on PostgreSQL, and R6's benchmark says whether any statement
then needs help. `MAX_EXECUTION_TIME` becomes `SET LOCAL statement_timeout`, with the
fallback keyed on SQLSTATE 57014.

### D5. The autocomplete query

`SELECT DISTINCT col ... LIKE ... ORDER BY col LIMIT n` reads the whole index on
PostgreSQL. R3 replaces it on PostgreSQL with a form that steps from one distinct value
to the next, and R6 measures it against the 500 ms limit.

### D6. Where NULLs sort

The probe placed NULLs where MySQL does. The port does the same, so that pages of
results hold the same rows on both brands; PostgreSQL's default would move every
observation with a NULL sort key from the first page to the last.

## Rulings

Made by the orchestrator on 2026-12-17 from R1's and R2's measurements, which ran on
the harness's two servers at test scale with crafted rows added. Where a ruling rests on
the complete-scale copy, it says so.

### On D1: confirmed

- Django's backend binds on the client by default. A tuple bound to `IN %s` is a syntax
  error in every binding mode; `= ANY(%s)` takes a list. That is the PostgreSQL form.
- A `jsonb` column comes back from Django's raw cursor as text, so the raw `json.loads`
  calls stand.
- Under `USE_TZ` the ORM returns a naive value from `timestamp without time zone` and an
  aware one from `timestamptz`. MySQL's are aware. The copy loads date-and-time columns
  as `timestamptz`, read as UTC.
- `ON CONFLICT DO UPDATE` refuses a source that repeats a key, and the row count after a
  replacing write differs from MySQL's. R4 checks the cart against both.

### On D2: one design for every searched column, resting on what is stored

Measured on the complete-scale copy: no value in any text column holds a character
outside ASCII, and none ends in a space. The design depends on that, so the copy checks
it and fails when it stops being true.

- **Every ASCII column and every string-search column**, the two that are not ASCII
  included: `COLLATE "C"`. Equality is `upper(col) = upper(%s)`, patterns are
  `upper(col) LIKE upper(%s)` (the same rows as `ILIKE` on ASCII, and the form the
  `upper(col)` index serves for a prefix), regular expressions `~*`, sorting
  `upper(col), col`, with a btree on `upper(col)` where MySQL has an index on the
  column. This reproduced MySQL's rows on every probe.
  It keeps MySQL's order on the ASCII columns, whose MySQL collation orders by the
  upper-cased byte. It does not on the two string-search columns that are not ASCII:
  MySQL orders those by Unicode weight, which puts every punctuation mark before the
  digits and letters, and bytes do not. Where a query takes only the first values in
  order, as the string-choice list does, that changes which values come back, so the
  difference is measured against the stored values and listed.
- **Trailing spaces.** MySQL's ASCII collation ignores them. The caller's text loses
  its trailing spaces before an equality on an ASCII column; stored values have none.
- **The caller's text on the two string-search columns that are not ASCII.** MySQL
  matches these without regard to accents. With only ASCII stored, folding the caller's
  text reproduces that for the characters the fold covers. Which fold, and exactly which
  characters it leaves different from MySQL, is measured in R3 against R2's probes and
  goes on the accepted-differences list.
- **Every other text column** (slugs, labels, category names, mult values): a
  nondeterministic ICU collation, `und-u-ks-level1`. It matched MySQL's equality,
  grouping and order on every probe, and needs nothing from the builder. It differs
  from MySQL's collation on code points that stored data does not hold; that is listed.
- **Rejected: a nondeterministic collation on a searched column.** ICU ignores the
  character `ascii_comparable` substitutes for one it cannot fold, regular expressions
  are refused, and a trigram index on such a column returned wrong rows. No trigram
  index is built in this stage on any column.
- **Rejected for this stage: twin columns holding MySQL's own weights.** It is the one
  candidate that stays exact when stored text is not ASCII, at the cost of two columns
  and two indexes per searched column, an import step and a weight table. It is the
  design to return to if the copy's check ever fails.
- **`is_ascii_column`** keeps reading the models as they are. The models are generated
  from the MySQL import, which this stage does not change, and Django sends no collation
  to the server for an unmanaged model. A marker that both imports write belongs to the
  import's stage.

### On D3: translate what translates, refuse the rest

Untranslated, 37 of the 142 patterns MySQL accepts gave different rows on PostgreSQL
and 34 raised. Translated, an ASCII column gave the same rows for 98 and refused 44,
with none different.

- A pattern is translated from ICU syntax to PostgreSQL's by a whitelist. Anything not
  on it is refused, and a refusal is the invalid-pattern response the application
  already gives.
- With only ASCII stored, the two string-search columns that are not ASCII take the
  ASCII rules, plus one: a pattern is refused if it holds a character outside ASCII
  whose case folding reaches ASCII (`ß`, the `fi` ligature, the Kelvin sign), because
  MySQL's engine folds whole strings and PostgreSQL's one character at a time.
- The validator translates first, then asks the server with a single-quoted literal, in
  its own savepoint.
- The refused constructs go on the accepted-differences list, and the help page's
  statement about ICU syntax goes with them.

### Three things the first runs of the suite on PostgreSQL turned up

- **A text column that holds mult ids.** `obs_mission_cassini.rev_no` is text in the
  import's schema and every value in it is an id written as digits; the application
  compares it with integers, which MySQL converts and PostgreSQL refuses. The copy
  loads such a column as an integer and fails if a value is not one. The model still
  says text; no ORM path reads the column.
- **Single precision.** MySQL shows its clients six significant digits of a `FLOAT`;
  PostgreSQL returns the shortest text that reads back exactly. A PostgreSQL connection
  reads such a value as MySQL shows it, so responses agree, and searches still compare
  with the stored value.
- **Byte-identical means byte-identical.** A change that added a grouping term to one
  cart statement on both brands was refused, though its results were the same. The term
  is rendered on PostgreSQL alone.

### rfrench on 2026-12-18: differences that only meaningless requests reach

A difference in the public API's answers is of no concern where only a request with no
meaning can reach it, such as a string search on a field that is not a string field, or
where it needs obscure characters that have to be escaped, which the database does not
hold. Such differences are recorded with their measurements and are not worked on
further; they are not decisions the gate waits for. A difference a meaningful request
can reach still is.

### After the reviews

- **Back references are refused on PostgreSQL**, with rfrench's agreement; look-behind
  and look-ahead are kept. Measured at test scale, a pattern with back references held
  a PostgreSQL backend for 12 s on one column and past a 60 s limit on another, where
  MySQL's own limit stops it in milliseconds; every slow case measured had one, and
  PostgreSQL answered the rest in milliseconds. No statement time limit is added in
  code: that is the server's `statement_timeout`, a deployment setting.
- **A term ordered on a column that is never NULL carries no NULL placement** on
  PostgreSQL, where the clause cost the results page its ordered index scan.
- **Listed, not changed:** the order of a MULTIGROUP field's choices (MySQL's JSON order
  against jsonb's); order and case-spelling inside a case-equal group on the two
  string-search columns that are not ASCII (at complete scale 18 of 11,074 distinct
  `obs_pds.note` values and 1 of 86 `hst_pi_name` values sit elsewhere, and the first
  hundred choices are the same set for every prefix tried); nested bounds PostgreSQL
  calls too complex; backtracking patterns MySQL fails and PostgreSQL answers.

### The golden suite's database

The harness's test scale imports the bundles the integration suite's import script
names. The suite passes against the harness's own MySQL server with CI's URL and
static-file settings: R6 needs neither the system server nor a new import.

## Steps

Each step is one agent's work, reviewed by a second agent that has not seen it, and
committed locally by the orchestrator after reading the diff. Opus does the steps that
design; Sonnet does the runs.

### R1. Facts the inventory left open (Sonnet)

Against the harness's PostgreSQL server and a throwaway schema: the three psycopg
behaviors in D1; whether the `unaccent` extension is in this build; whether Django's
backend quotes as `sql_builder.quote_identifier` expects; and which of the inventory's
"unverified" notes on dates and time zones hold. A short findings file, no code.

### R2. Text and regular-expression prototypes (Opus)

On the test-scale copy. For D2, the candidate designs with, for each, the rows MySQL
returns and the rows PostgreSQL returns for the behaviors
`integration_tests/test_api/test_ascii_columns_api.py` pins and the reliance table in
the inventory's section 5.3. For D3, the list of differing constructs. The orchestrator
rules; the rulings are written into this plan.

### R3. The dialect seam (Opus)

One dialect object in `opus_app.apps.tools`, chosen from the Django connection's
vendor. `sql_builder` renders through it. Everything the inventory's section 3 lists has
a PostgreSQL rendering: quoting, `IN` expansion, the hints, `REPLACE INTO`, the
multi-table and limited deletes, the grouped column, regular expressions, the first
element of a JSON list, longitude arithmetic, timestamps, lock timeouts, error codes.

- The MySQL dialect's output is byte-identical to today's; the existing tests are the
  proof and are not edited.
- New unit tests pin the PostgreSQL text of every construct. They need no server.
- Longitude arithmetic and the JSON first element are search risks, so each gets a test
  that compares values against MySQL's on the test-scale copy, not only text.

### R4. The views and the raw SQL (Opus, after R3)

The execute sites outside the builder, which the inventory's section 3 counts and
names, go through the seam: the cart, the search build and its locks, results,
metadata, pruning, `db_utils`, `file_utils`, `schema_guard`. The settings select the
backend by brand, and `opus_config` stops describing PostgreSQL as unimplemented for
the web application while `opus_import` goes on refusing it. Raw `json.loads` calls on
JSON columns accept what each driver returns.

### R5. The copy as a tool, and the application's schema (Opus, alongside R4)

`brand_copy` loads one collation into every text column. It learns D2's column classes
from the import's table schemas, creates what R2's ruling needs (expression indexes,
twin columns, collations), and verifies them. The models are generated for PostgreSQL
by the existing inspectdb script and compared with the MySQL ones; a difference that is
not a type name is a finding.

### R6. End to end (Sonnet runs, orchestrator reads)

- **Unit suite and gates** on the branch: `scripts/run-all-checks.sh`.
- **The golden-response suite on PostgreSQL.** It needs the import the goldens were made
  from, copied to PostgreSQL. Where that import lives and whether it can be built in the
  harness's own MySQL server, without the system server, is the first thing this step
  establishes; if it needs the system server or the full holdings, the step stops and
  asks rfrench.
- **Every failing golden is classified**: a defect (fixed), an order-only difference
  (listed), or a difference in which rows match (listed, with its cause).
- **The web benchmark on both brands**, at complete scale, on an idle machine: gunicorn,
  Django and the database, the same scenarios, three alternating sessions. The
  harness's capture and its InnoDB monitors are MySQL-only; this step adds only what
  timing the application on PostgreSQL needs.

### R7. Review (Opus, two fresh agents; then CodeRabbit)

One reviewer on the seam and the views, one on the text design and the copy. The
orchestrator rules on every finding.

### R8. Gate report (orchestrator)

`critiques/` gets the stage's report: end-to-end times on both brands with their result
files, the accepted-differences list, what the stage cost, what the import would need
(the inventory's sections 1 and 2, updated by what this stage learned), and a
recommendation. rfrench decides whether the import is planned.

## Order and what can run together

R1 first. R2 and the MySQL-identical half of R3 can run together. R4 and R5 follow R3
and R2's rulings. R6 follows both. R7 reviews the whole. R8 closes the stage.

## Risks

- **Text semantics** is the largest. If R2 finds no design that keeps which rows match,
  the stage stops there with the evidence, before the seam is built around it.
- **The golden suite's database** may not be reproducible on this machine. The fallback
  is the import suite's mini-holdings fixture plus the web scenarios, which is a weaker
  check and would be stated as such in the gate report.
- **The pinned SQL text** in the integration suite covers MySQL only. PostgreSQL's text
  is pinned by new unit tests, so a later change to the builder is checked on both.
