.. _dev_guide_benchmarks_probe:

Comparing MySQL with PostgreSQL
-------------------------------

The import and the web application run on either brand. ``bench_import`` times an
import on either (:ref:`the import benchmark's brand
<dev_guide_benchmarks_import_postgresql>`), and two comparisons time the application's
work on the brands: ``bench_web`` runs the web application itself on either, on
PostgreSQL against a schema an import built or a copy of a MySQL import (:ref:`the web
benchmark's brand <dev_guide_benchmarks_web_postgresql>`), and the
**cross-server probe** replays the statements OPUS issues on MySQL on PostgreSQL,
translated by the probe's own translator rather than rendered by the application. It
copies one MySQL import into the harness's PostgreSQL server value for value, translates
the statements a ``bench_db`` capture recorded into PostgreSQL's dialect, runs every
captured read and search build on each server by the same rules, and sets the two
servers' times side by side only for the statements that return the same rows on both.
Three commands make it, each run from the root of a checkout as
``python -m benchmarks.<name>``:

``brand_copy``
    Dumps a MySQL schema, measures the translator's text profile from it, loads it into
    PostgreSQL (and, for a load-time comparison, back into MySQL), and proves the copies
    hold the same values.

``pg_dialect``
    Translates a capture's statements and counts what it did with them.

``brand_probe``
    Runs a capture's statements on one server as one **session**, shows what a session
    sends, and compares sessions of the two servers.

..
   The section "The copy", which stood here, is in docs/dev_guide_benchmarks.rst.

The translator
~~~~~~~~~~~~~~

``translate`` in ``benchmarks/pg_dialect`` turns one captured MySQL statement into the
statement PostgreSQL is to run over the same rows, or names why it does not. Statements
that set session state, control transactions, define or show the schema, and the
general log's ``None`` are **not replayed**. A statement holding a construct no rule
covers is **refused**, with the reason and the text it names: an unknown function, a
MySQL-only keyword or operator, a sort key the text profile does not list, among others.
Nothing unknown is passed through. ``RULES`` and ``REFUSALS`` in
``benchmarks/pg_dialect/_result.py`` list every rule and every reason with what each
means, and a translation records the rules that changed it.

The rules keep MySQL's meaning where PostgreSQL's differs. Identifiers are
double-quoted in their exact case, and string literals are written so PostgreSQL reads
the same value. The ``MAX_EXECUTION_TIME`` hint is removed and its limit kept for the
runner, except on a write's own ``SELECT``, where the statement is refused: MySQL
would honor the hint on that ``SELECT`` timed alone and not on the write. Other hints,
index hints and comments are removed. ``LIMIT offset, count`` is
rewritten. A sort key on a column that can be NULL gets ``NULLS FIRST`` ascending and
``NULLS LAST`` descending, where MySQL puts NULLs. A sort key on a text column sorts by
the column where the profile classes it ``bytes``, by ``upper(column)`` where it classes
it ``upper``, and is left as it is where it classes it ``differs`` or ``unmeasured``, in
which case the translation is **flagged** ``order_may_differ``. A sort key naming a
select-list item in another letter case, which MySQL matches, is written as the item
spells it; a sort key that is a position in a select list holding ``*`` or ``x.*`` is
refused. A sort key on an ``enum`` is left as it is, since both servers sort an enum
by member position; but MySQL compares an enum by its string in ``MIN``, ``MAX``,
``<``, ``<=``, ``>``, ``>=`` and ``BETWEEN``, where PostgreSQL uses the position, so a
statement using an enum column there is refused, whether the column stands alone or
inside a call, a parenthesized expression, a ``CASE`` expression or a subquery, an
``ANY``, ``SOME`` or ``ALL`` one included. MySQL also reads an enum beside ``=``,
``<>`` or ``!=`` and a number as its member index, which PostgreSQL refuses, so that
statement is refused as well. ``LIKE`` on a column the profile
classes ``upper`` becomes ``upper(column) LIKE upper(pattern)`` (and ``upper()`` of an
``ESCAPE`` character), which the copy's ``upper()`` index can serve for a prefix; any
other ``LIKE`` becomes ``ILIKE``. Both are case-insensitive as MySQL's collations are,
and both keep a backslash escape's meaning. ``=`` on text is left as written, and so is
case-sensitive in PostgreSQL. ``REGEXP`` becomes ``~*`` and is flagged
``regex_dialect_differs``, since the two servers' regular-expression dialects differ.
An ``INSERT ... SELECT`` comes back with its target table, its columns and its
``SELECT``.

::

    python -m benchmarks.pg_dialect CAPTURE --profile DIR/text_profile.json --show refused

prints the capture's statements counted per class and outcome, per rule, per flag and
per refusal reason, and lists each refused statement; ``--show all`` lists every
statement beside its translation.

Sessions
~~~~~~~~

``python -m benchmarks.brand_probe run --brand mysql|postgresql --copy DIR`` runs a
whole capture on one server and appends one run of kind ``brand_probe`` to the label's
result file, whose name carries the brand. ``--copy`` names the copy's dump directory.
It refuses a copy whose three-way verification of ``--database`` (``opus_probe`` unless
given) is not clean, with the command to run, and reads the text profile that
verification used, refusing it if its bytes have changed since or it profiles another
schema than the copy's. On MySQL it runs against the copy's reload, which went through
the same bulk load as the PostgreSQL copy; ``--mysql-copy source`` runs it against the
schema the import built instead, as a control. On PostgreSQL it runs against the schema
of the source's name in ``--database``. The result records which MySQL schema was timed,
the PostgreSQL database, the collation of the copy's text columns there, and the
completion records of the loads the verification read (``verified_loads``). On the
reload it refuses a capture whose executed statements name the source schema, which
they would read there. On PostgreSQL it refuses a copy holding rows a ``bench_web`` run
saved and did not put back, naming the command that puts them back, and a scratch schema
name longer than PostgreSQL keeps (63 bytes).

A session never starts a server. It refuses to run while the other server the harness
owns is running, since the two would compete for the machine, and refuses a server that
is not held to the memory budget in its scope (:ref:`dev_guide_benchmarks_pg_scope`):
MySQL has to have been started with ``bench_server start --memory-scope``, and its
restarts during the session start it the same way. The budget is ``server.toml``'s
unless ``--memory-budget-gb`` gives another, as the server was started with; the
session reads the limit from the running scope, records it, and stops when a reading
does not match. It records the scope's ``memory.peak`` at the end of each pass, and in
a cold pass the largest of the peaks read before each restart, since each start makes a
new scope. A MySQL session holds the lock ``bench_web`` and ``bench_generation`` take
(``web_runs.lock`` in MySQL's data root) exclusive while it runs, as ``brand_copy``'s
``load-mysql``, ``drop-reload`` and ``verify`` do, so none of them can use the server
meanwhile, and it is refused while one of them runs; the lock is taken
without waiting, so no two commands ever wait on each other. Each captured statement is

* a **read**: executed, and every row fetched;
* a **locking read** (``FOR UPDATE`` or ``FOR SHARE``): the same, inside a transaction
  begun before the clock starts and rolled back after it stops;
* a **build** (``INSERT ... SELECT``, a search filling ``search_results``): two units.
  The build runs at the statement's place: a table with the target's definition is
  created empty in a scratch schema of the probe's own (``bench_probe_scratch`` unless
  ``--scratch-schema`` names another), a transaction is begun, and the clock runs from
  the insert into it through the commit; the table is dropped after. Its ``SELECT``
  alone runs next, executed and fetched like a read;
* a **write** that reads nothing, which is counted and never executed;
* **not replayed** or **refused**, as the translator says, counted by reason; each
  refusal is listed with its reason.

The scratch schema is made when the session starts, with a table,
``brand_probe_scratch_mark``, that marks it as the probe's, and dropped when the session
ends, whether it finishes or fails. A schema of that name without the mark is someone
else's: the session refuses it and touches nothing, as it does a schema it could not
create. One with the mark, which a session that could not drop it left, is dropped and
made again. When the drop at the end fails
after the session itself failed, the session's own failure is the one reported, with the
drop's failure added to it.

The **clock** is the client's wall time, ``time.perf_counter``, around the execution
and the fetch of every row, by the same code on both servers. The time to the end of the
execution and the time to the last row fetched are recorded apart as well as their sum,
which is the time compared. A statement that carried
``MAX_EXECUTION_TIME`` keeps it on MySQL, in its text; on PostgreSQL the same limit is
set as ``statement_timeout`` before the clock starts and reset after it stops. A
statement stopped by its limit is recorded as a **timeout**, any other failure as an
**error** with its class (the driver's exception, and MySQL's error number or
PostgreSQL's SQLSTATE), and the session goes on; a failure of anything outside the clock
ends it.

A connection is set up outside the clock when it opens: on MySQL with the session state
the capture's own ``SET`` statements leave a connection in (for each setting, the last
value the capture sets, which may only be the character set, ``autocommit``, the
transaction's isolation and ``innodb_lock_wait_timeout``, each to a value that reads no
variable; a capture setting anything else is refused); on PostgreSQL with the schema as
its search path,
``standard_conforming_strings`` on and the time zone UTC. A session makes two
**passes**, as ``bench_web`` has two cache states:

* the **cold** pass restarts the server before each block, and runs the block once on a
  new connection, as the application's first request after a restart has. On MySQL the
  restart alone is cold, since the server reads its files past the page cache; the run
  records the buffer pool's data pages once it answers. On PostgreSQL it is
  ``pg_server``'s cold restart (:ref:`dev_guide_benchmarks_pg_scope`), and the run
  records the data directory's pages cached when the server stopped and after the
  eviction. Each start is checked: the buffer pool's data pages on MySQL, and the pages
  still cached after the eviction on PostgreSQL, may be no more than the limit
  ``brand_probe.toml``'s ``[cold_start]`` tables set for the brand, and a start above it
  stops the session with an error naming the figure, its value and the limit. The
  file's comments say how each limit was chosen.
* the **warm** pass restarts nothing, and opens one connection that every block runs
  on, as the application keeps each worker thread's connection across requests for
  ``conn_max_age`` seconds. Each block runs once untimed and then ``web.toml``'s run
  count for the scale (``--repetitions`` replaces it, and must be one or more), so a warm figure is the time of a
  block on a connection already in use, whose pages, and the server's other caches, the
  same block filled a moment before. After each execution, outside the clock, the
  connection is left as it was: a transaction still open is rolled back (PostgreSQL's
  driver says whether one is; MySQL is sent the rollback regardless), the statement
  limit is lifted, and the block's scratch tables are dropped. A failure that breaks the
  connection is recorded on its statement, a new connection is opened in its place, and
  the pass lists each one, beside any transaction it found open.

What a connection itself costs is measured apart, after the passes, and counts in no
block's figure. A number of fresh connections are each opened, set up, sent
``SELECT 1`` and closed, each step timed; and one small block (``pages.broad/page_1``
where the capture has it, its first block otherwise) is executed that many times on a
fresh connection set up outside the clock, then again on the same connection. The
difference between the two is what a new connection adds to a request, which the
application pays when a connection passes its age and is opened again.

``--pass`` makes one pass only, and ``--block`` limits the session to the blocks it
names. **Planner variants** are settings a PostgreSQL session also runs under, in the
passes the variant names, set on the pass's connection after the set-up and stored under
the variant's name beside the server as configured, which stays the baseline. They are
data, in ``benchmarks/scenarios/brand_probe.toml``, whose comments say what each one
asks; ``--no-variants`` leaves them out. One sets ``max_parallel_workers_per_gather`` to
zero, so that every statement runs in one process, as MySQL runs it. After
the passes, each executed statement's plan is recorded once, per variant: on MySQL by
``EXPLAIN ANALYZE`` and ``EXPLAIN FORMAT=JSON`` as ``bench_db`` records them, on
PostgreSQL by ``EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)``; the result keeps the
summary (the plan's shape, its node types and indexes, its rows, and on PostgreSQL the
shared buffers hit and read), and the plans whole go to the session's scratch directory.

Per unit and execution the run records the time, its execution and fetch parts, the
outcome, the row count and two **checksums** of the rows: one over the rows in the order
returned, one over them sorted. The first rows of each unit are kept as canonical text
in the scratch directory,
``benchmarks/scratch/<session>/<side>_<scale>/brand_probe/<brand>_<time>/``, beside the
plans and a copy of the run. The run's details also list every captured statement with
what the probe did with it, the translator's rules, flags and reason, and its
top-level ``ORDER BY`` and ``LIMIT``.

``python -m benchmarks.brand_probe show --brand B --capture C --copy DIR`` prints every
statement a session on that server sends, block by block, each marked as set-up,
untimed, timed or clean-up, and connects to nothing; it takes ``--mysql-copy``,
``--database``, ``--block`` and ``--scratch-schema`` as ``run`` does, ``--variant``
to show a planner variant's set-up, and refuses an unverified copy as ``run`` does.

Rows the two servers return
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The checksums are taken over a **canonical text** of each row, written by
``benchmarks/brand_probe/_canonical.py`` so that one value read by either driver gives
one text. Each field is a tag and a text: a number of any type (an integer, a decimal, a
double, a boolean) is its exact decimal value, without trailing zeros, a double taken at
its shortest round-trip form; text and enum labels are the string; binary values are
hexadecimal; a date and time is written to the microsecond, a zone-aware one in UTC. A
column the result set types as single precision (MySQL's ``FLOAT``, PostgreSQL's
``real``) is narrowed to 32 bits and written to six significant digits, which is what
MySQL's driver receives and what PostgreSQL's 32-bit value rounds to; a column typed as
JSON is parsed and written with its keys sorted, so ``jsonb``'s order and spacing do not
count. The module's docstring gives the rule for each type.

The **verdict** on a statement compares every successful execution of it on every
session of the two servers:

``equal``
    The same rows in the same order.
``equal_unordered``
    The same rows in another order, with the reason: ``no_order_by`` (the statement has
    no ``ORDER BY`` at its top level), ``order_may_differ`` (the translator flagged its
    order), or ``neither``, which is a finding: a statement that orders its rows, and
    whose order the translator expected to reproduce, came back in another order. An
    ``ORDER BY`` over a column with repeated values is the usual cause: each server
    breaks the ties its own way, and the differences file shows which rows moved.
``different``
    Other rows, with ``limit`` where the statement has a ``LIMIT``, which over an order
    that is not total may pick other rows, and ``no_limit`` otherwise. A build whose
    ``SELECT`` is equal but whose two inserts wrote different numbers of rows is
    ``different`` too.
``timeout``, ``error``
    An execution failed on one server or both, in the passes named; a failure in one pass
    leaves the statement compared in the other.
``missing``
    One server has no successful execution of it at all.
``not_run``
    In one pass, neither server executed it: it is neither counted nor timed in that
    pass.

A server whose own executions of a statement disagree is named **unstable** beside the
verdict. Only ``equal`` and ``equal_unordered`` statements, in a pass in which no
execution of them failed, are timed for comparison.

Comparing sessions
~~~~~~~~~~~~~~~~~~

::

    python -m benchmarks.brand_probe compare RESULT.json...

takes the result files of one or more sessions of each server and refuses them unless
they share one capture, one copy directory, one verified dump (the dump the
``verified_loads`` name; sessions that record none are compared only with each other,
and the comparison then says that nothing shows they timed copies of one dump),
one text profile, one way of connecting and the one memory limit read from the servers'
scopes; among the PostgreSQL sessions, one database, one text collation and one set of
settings per planner variant's name; and among the MySQL sessions, one MySQL schema timed
(the reload or the source) and one buffer pool size, as their result files record it. A MySQL session records the database whose verification it
read, which does not change what it timed, so MySQL sessions run with the default
``--database`` may be set beside PostgreSQL sessions on another database's copy. A
result file whose sessions record none of these is refused, naming what it lacks. It
prints Markdown:

* the capture, the profile, the database, the collation and the MySQL schema timed; the
  sessions, each with its start, load average, passes, whether the other server was
  running, its MySQL schema, its memory limit, the largest ``memory.peak`` of its
  passes, and its least cold start: the largest value its cold-start figure took,
  beside its limit;
* the PostgreSQL runs: every column headed "as configured" is the server as its
  configuration file sets it, the baseline set against MySQL; a column headed
  "variant" is the same server with the variant's settings, listed with them, and is
  never the baseline;
* per pass, a table of blocks, a table of search builds and a table of totals by
  scenario family. Each row gives each server's figure, the median over its sessions of
  the medians over each session's executions, with the number of sessions behind it and
  their spread; the ratio of PostgreSQL's to MySQL's; and whether the two are
  **apart**: ``yes`` when the range of one server's session figures does not overlap
  the other's, ``no`` when it does, and ``too few sessions`` when either server has
  fewer than two, since one session says nothing of a server's own noise. A block's
  figure is the sum of its statements that are compared, a build counted by its insert
  and not its ``SELECT`` alone; a family's is the sum of its blocks, taken only from a
  session that ran each of them. Every block and family row says how many of its
  statements were compared, of how many executed. The warm pass adds each planner
  variant's median, sessions and ratio, left out where the variant changes which
  statements are compared, and a table of the share of each family's compared warm
  time each server spent fetching rows rather than executing;
* per pass, every executed statement left out of the sums, under each PostgreSQL run,
  with its verdict and reason and what each server did with it: the median time of
  its successful executions, the timeouts with the statement's limit, and the errors by
  class;
* each server's connection cost, medians over the samples and then over the sessions: a
  fresh connection in all and by step, and the small block on a fresh connection against
  the same connection's next execution, with the difference; under it the connections a
  failure broke and the transactions found open;
* the statements per verdict, per pass and PostgreSQL run, and ``equal_unordered`` per
  reason;
* every statement that is not ``equal``, per pass and PostgreSQL run, with its verdict,
  reason, row counts and the server it was unstable on; the refused statements; and the
  counts of what was not replayed.

For each statement ``different``, or ``equal_unordered`` for no reason, the first rows
in which the two servers differ are written to a file named in the list, under
``--differences`` (the first PostgreSQL session's scratch directory unless given).
``benchmarks.compare`` does not compare probe sessions; its ``--brands`` compares web
sessions.

What it measures, and what it does not
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

It measures how long each server takes to answer the statements one commit's web
scenarios issue, as one client on the same machine sees it, on the same rows, with each
server tuned by the rules of its own documentation from one memory budget
(:ref:`dev_guide_benchmarks_tuning`, :ref:`dev_guide_benchmarks_pg_tuning`) and held to
that budget by its scope, cold and warm; and whether the rows are the same. It does not
say which server is faster for OPUS, and these differences between the two stand in
every figure:

* **Text comparison.** The copy's text columns are compared by byte value on PostgreSQL
  (``COLLATE "C"``), and the source's case- and accent-insensitively on MySQL, as the
  import's MySQL collations compare them. Comparing bytes is cheaper, so every sort,
  join, ``=`` and index search on text costs PostgreSQL less by design. The translator
  keeps MySQL's order where it matters by sorting on ``upper()``, which PostgreSQL pays
  for. A copy loaded with
  ``--text-collation`` measures what linguistic comparison costs PostgreSQL; the
  comparison refuses to set sessions of two collations side by side.
* **Parallel workers.** PostgreSQL may run one statement in several processes, and
  MySQL runs each statement in one. The variant ``parallel_query_off`` times
  PostgreSQL in one process per statement as well.
* **Caching.** Each server caches within the same limit: MySQL's buffer pool takes half
  or five eighths of it, by the budget's size, which leaves room in the scope for the
  import's key builds (:ref:`dev_guide_benchmarks_pg_scope`), and its files are read past
  the page cache; PostgreSQL's shared buffers take a quarter, as its documentation
  recommends, and the page cache of its files has what the scope has left. The bytes each
  can hold in memory differ, as do the forms they hold them in.
* **One connection.** One client runs one statement at a time, so nothing about
  concurrent load is measured.

It does not measure OPUS on PostgreSQL. The statements are MySQL's, translated: the
application issues its own on PostgreSQL, which ``bench_web --brand postgresql`` times
(:ref:`the web benchmark's brand <dev_guide_benchmarks_web_postgresql>`). Writes other
than the search builds are not run; the time the application spends around a statement,
and the network, are outside the clock. A warm figure leaves out what opening a
connection costs, as most of the application's requests do; the connection cost table
gives it separately. A fetch is timed as each driver receives and
decodes rows, so the share spent fetching differs by driver as well as by server. A
statement whose rows differ, or that failed in a pass, is reported, never timed. At test
scale the times are too small, and too easily moved by the machine, to say anything
about the complete database.

Running one comparison
~~~~~~~~~~~~~~~~~~~~~~

From a MySQL schema an import built, to the comparison table. Run every command in one
bash shell, from the root of the checkout, with its virtual environment active, on a
machine set up as above with both servers initialized
(:ref:`dev_guide_benchmarks_setup`). The commands are separate processes, so the one
variable they read from the environment has to be exported, not only set: ``bench_db``
reads the scale's scenario, which names the holdings through ``PDS_DROPBOX_ROOT``. The
other variables below are read by the shell alone. Only one server runs during anything
timed: the capture, each load, and each session. The first step, each turn of the
sessions and the last step stop both servers before they start one, so each holds
whether a server was left running or stopped; stopping a server that is already stopped
does nothing. First name the schema, the change's tag, the label of
the capture and the copy, the labels of the probe's sessions (one session of each
server per label), the date their result files are named by, and the dump directory,
which must not exist yet or be empty, and needs room for the schema's rows::

    unset PYTHONPATH
    export PDS_DROPBOX_ROOT=<the directory holding holdings/ and pds4-holdings/>
    schema=bench_test_before_a_1
    tag=PR-probe
    capture_session=c1
    probe_sessions='p1 p2 p3'
    date=$(date +%F)
    copy=~/opus_bench/copy/${schema}_$capture_session

1. Stop PostgreSQL and start MySQL::

       python -m benchmarks.pg_server stop
       python -m benchmarks.bench_server stop
       python -m benchmarks.bench_server start

2. Capture the web scenarios' statements on the schema. ``bench_db`` empties the
   schema's search tables first, so the copy is taken after it, holding the searches the
   capture's statements name::

       python -m benchmarks.bench_db --scale test --side before --pr "$tag" \
           --session "$capture_session" --python .venv/bin/python --repo-root . \
           --schema "$schema" --dump-queries
       capture=benchmarks/scratch/$capture_session/before_test/queries_before.sql

3. Dump the schema and measure its text profile, check what the translator makes of the
   capture (a refused statement is listed with its reason), and load the dump back into
   MySQL, which ``verify`` compares with the source::

       python -m benchmarks.brand_copy dump --dir "$copy" --schema "$schema"
       python -m benchmarks.brand_copy profile --dir "$copy"
       profile=$copy/text_profile.json
       python -m benchmarks.pg_dialect "$capture" --profile "$profile" --show refused
       python -m benchmarks.brand_copy load-mysql --dir "$copy" --replace \
           --scale test --side before --pr "$tag" --session "$capture_session"

4. Stop MySQL, start PostgreSQL, and load the copy (``--replace`` replaces an earlier
   copy of the same schema)::

       python -m benchmarks.bench_server stop
       python -m benchmarks.pg_server start
       python -m benchmarks.brand_copy load-postgresql --dir "$copy" --replace \
           --scale test --side before --pr "$tag" --session "$capture_session"

5. Start MySQL beside it, nothing being timed, and prove the copy exact::

       python -m benchmarks.bench_server start
       python -m benchmarks.brand_copy verify --dir "$copy"

6. Run the sessions, alternating the servers: for each label a MySQL session, then a
   PostgreSQL session, each with the other server stopped and its own started in its
   memory scope. Alternating spreads whatever drifts on the machine over both servers,
   and several sessions of each give the comparison the spread of each server's figures
   and its verdict on whether they lie apart. The subshell stops at the first command
   that fails::

       (
           set -e
           for label in $probe_sessions; do
               python -m benchmarks.pg_server stop
               python -m benchmarks.bench_server stop
               python -m benchmarks.bench_server start --memory-scope
               python -m benchmarks.brand_probe run --brand mysql --capture "$capture" \
                   --copy "$copy" --scale test --side before --pr "$tag" \
                   --session "$label" --date "$date"
               python -m benchmarks.bench_server stop
               python -m benchmarks.pg_server start
               python -m benchmarks.brand_probe run --brand postgresql \
                   --capture "$capture" --copy "$copy" --scale test --side before \
                   --pr "$tag" --session "$label" --date "$date"
           done
       )

   A server started with a budget other than ``server.toml``'s, through
   ``--memory-budget-gb`` on ``bench_server start`` or ``pg_server start``, needs the
   same ``--memory-budget-gb`` on its ``brand_probe run``, which otherwise refuses it.
   ``--mysql-copy source`` on the MySQL sessions times the schema the import built
   instead of the reload, under labels of their own, since the comparison refuses to
   mix the two.

7. Compare the sessions. Each result file is in the results directory,
   ``[results] root`` in ``server.toml``, which is ``~/opus_bench/results`` unless the
   machine's copy of that file says otherwise, under a name made of the date, the tag,
   the side, the scale, the server and the label. Name each file exactly, so that no
   other file whose label begins the same way is read::

       results=~/opus_bench/results
       files=()
       for label in $probe_sessions; do
           for brand in mysql postgresql; do
               files+=("$results/${date}_${tag}_before_test_${brand}_${label}.json")
           done
       done
       python -m benchmarks.brand_probe compare "${files[@]}"

8. Leave the machine as the other commands expect it, with MySQL running outside any
   scope::

       python -m benchmarks.pg_server stop
       python -m benchmarks.bench_server stop
       python -m benchmarks.bench_server start

