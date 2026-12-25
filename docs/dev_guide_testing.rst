.. _dev_guide_testing:

Testing
=======

There are three test suites. They are split by **what each one needs to run**, rather than
by a marker, so that the split cannot be defeated by a test that forgets to declare
itself:

``tests/``
    The holdings-free suite. It needs no database and no PDS files. ``pytest`` with no
    arguments runs this one and nothing else, because ``testpaths`` in ``pyproject.toml``
    names it.

``import_tests/``
    The import pipeline, end to end, against a few megabytes of real archive metadata
    checked into the repository. It needs a MySQL or PostgreSQL server, but no PDS
    holdings and no database anyone prepared. :ref:`dev_guide_import_fixture` describes the fixture it
    runs against.

``integration_tests/``
    What OPUS *answers*, checked against a database a real import has populated. It needs
    that database, and some of its tests need the PDS holdings behind it, so it runs on a
    machine at the Ring-Moon Systems Node.

The second and third are asked for by name. That is what keeps the everyday ``pytest``
fast and offline.

Measuring how fast the import and the web application are is not a test suite: it is
the benchmark harness under ``benchmarks/``, which :ref:`dev_guide_benchmarks` describes.
Its own code is unit-tested under ``tests/benchmarks/`` like everything else.

.. _dev_guide_testing_opus_config:

What every run needs first
--------------------------

**Set** ``OPUS_CONFIG`` **before running any of them**, including the suites that never
touch a database::

    export OPUS_CONFIG=$PWD/tests/fixtures/opus_ci.toml

``tests/fixtures/opus_ci.toml`` is a checked-in dummy configuration: its credentials
connect to nothing and the paths it names are under ``/tmp``. Point the variable at a real
installation's file only when running the integration suite.

It is needed for every run, and not only for the tests that use Django, because
``pyproject.toml`` names ``opus_app.settings`` as the Django settings module for pytest.
``pytest-django`` imports that module once when the session starts, and importing it reads
the OPUS configuration file -- so a session that collects nothing but
``tests/opus_support`` still reads it. Without the variable, pytest stops during startup
with :exc:`~opus_config.config.ConfigError` naming it, before a single test runs.

Running the holdings-free suite
-------------------------------

::

    pytest                                   # the whole suite
    pytest -n auto --dist loadscope          # the same, in parallel, as CI runs it
    pytest tests/opus_support/test_units.py  # one file
    pytest -k parse_form_type                # one test by name

It takes seconds, needs nothing installed but the ``dev`` extra, and is what to run while
working on anything.

``--dist loadscope`` keeps each test module on one worker, which matters for the modules
that mock time or share a fixture.

Warnings are errors here, so a third-party deprecation cannot rot unnoticed. Admitting one
that cannot be fixed here means adding a narrowly-scoped ``filterwarnings`` entry to
``pyproject.toml``, with a comment saying which package raises it and why.

Coverage is deliberately **not** measured by this suite; `Two coverage configurations`_
says which run measures what, and why ``pytest --cov`` on its own needs
``--cov-fail-under=0``.

Running the import suite
------------------------

``pytest import_tests`` needs a MySQL or PostgreSQL server and nothing else -- no
holdings, no import, no prepared database.

It looks for that server in two places. ``OPUS_TEST_DB_HOST``, ``OPUS_TEST_DB_USER``,
``OPUS_TEST_DB_PASSWORD``, ``OPUS_TEST_DB_BRAND`` and ``OPUS_TEST_DB_DATABASE`` name one
for the suite alone, and are read as a set: if any of them is set, the environment is
what describes the server, and the others default to ``root`` with no password on
``127.0.0.1``, the ``MySQL`` brand and no database. If none of them is set, the host,
user, password, brand and database come from the ``[database]`` table of the
``OPUS_CONFIG`` file -- which every run of the suite already has, since ``pytest-django``
configures Django from it at collection -- so a configuration that already names your
own database server needs no second set of variables.

Only those are taken from that file; the schema it names is never touched. Each run creates schemas named ``opus_import_test_<pid>`` and drops every one of
them when the session ends, pass or fail, so nothing is left on the server to clean up.
The privileges the account needs for that are each brand's own, and are given below.

There is no third source, and no guessing between the two. With ``OPUS_CONFIG`` pointing
at ``tests/fixtures/opus_ci.toml`` -- which is what ``scripts/run-all-checks.sh`` sets
when you have not exported one -- the suite tries to connect as that dummy configuration's
``opus_ci_user`` and fails rather than falling back to ``root``, and a file that cannot be
read at all stops the session outright. Export a real configuration, or the three
variables, to run against something else.

**The brand** is what the whole suite runs on: the import runs it starts, the schemas it
creates, copies and drops, and every statement a test sends to read or plant rows. The
goldens are the same on both. Where the two servers ask a question differently -- a
catalog read, a named lock, a JSON array, a statement that drops a key -- the test asks
it through ``import_tests/tools/brand_sql.py``, which gives each brand's form, and
``import_tests/tools/schema_copy.py`` copies a schema either way. A test of something
one brand alone has skips on the other. MySQL has no level above the schema, and
ignores the database. On PostgreSQL the variables also name the database to
create the schemas in, which must exist::

    OPUS_TEST_DB_BRAND=PostgreSQL OPUS_TEST_DB_HOST=<host or socket directory> \
    OPUS_TEST_DB_USER=<user> OPUS_TEST_DB_DATABASE=<database> \
    pytest import_tests

On PostgreSQL, give the suite a database of its own, one nothing else uses while the
suite runs. Beside its schemas, a few tests reach the database itself. The test that
kills an import waits until no session of the database names itself ``opus_import``
(the import's ``application_name``), since one session cannot see another's schema, so
any other import connected to the database keeps it waiting until it fails. One test
gives the database a ``statement_timeout`` for a moment, which every session that
connects meanwhile takes, and then puts back the setting the database had, or none.
The schema comparer's tests make a publication, a foreign-data wrapper with its server,
and the extension ``citext``, and remove what they made; a test that would make one the
database already has skips and leaves it as it is.

On MySQL the account needs every privilege on the schemas named
``opus_import_test_%``: it creates and drops them, and in them creates, alters and drops
tables and views (``obs_general`` is a view), and reads and writes their rows.

On PostgreSQL the account needs ``CREATE`` on that database, to create its schemas (and
the comparer's publication and ``citext``), and to set ``session_replication_role``, which
the tests that plant a row its foreign keys would refuse set to ``replica``: a superuser
may, as may an account granted ``SET`` on that parameter. A few tests need more, and an
account without it skips them, the reason naming what it lacks. The test that gives the
database a ``statement_timeout`` needs the database's owner or a superuser. The schema
comparer's test of an object of every kind, and its planted foreign table and operator
family, need a superuser, since only a superuser may make a foreign-data wrapper, an
operator family or a publication of a whole schema.

It runs serially: the run is one long import followed by fast assertions, so ``-n`` buys
nothing, and a session-scoped fixture under xdist would run the import once per worker
into the same schema.

**The import counts the cores of the machine a session runs on**, and the main run's
``workers = "max"`` and ``index_workers = "max"`` resolve to the ceiling they give; the
goldens do not depend on the count. A session that asks for a fixed count asks for no
more than a four-core machine's ceiling, 3, so it is never lowered on a GitHub-hosted
runner. The main run computes its observations in a pool at that ceiling, in tasks of 5
index rows so that the fixture's small indexes split across several workers, and builds
its keys over as many connections; a session that sets no ``workers`` of its own, as the
negative cases do not, computes in one process (:ref:`dev_guide_import_fixture`).

.. _dev_guide_testing_web_answers:

**The web application's statements run on the server here too.** The unit suite checks
the text of each statement the dialect layer (``opus_app/apps/tools/sql_dialect/``)
renders, with no server behind it; ``import_tests/test_web_answers.py`` sends them. It
copies the main run's schema and makes the requests that
``import_tests/tools/web_requests.py`` lists of the web application serving the copy, in
one ``opus_manage shell`` process under the copy's configuration, through Django's test
client and with the cache that configuration gives it. The requests are the public API's
and the ``prune`` command's: string searches of each query type on ASCII and non-ASCII
columns, in mixed case, with accents, fullwidth letters and trailing spaces; regular
expressions with look-ahead, look-behind and a back reference; numeric, time and
longitude ranges of each query type; multiple-choice and surface-geometry constraints;
sorting, paging and counts; multiple-choice counts, range endpoints and string-search
choices, including choices whose statements reach their time limit; metadata,
categories, files and images; the cart from adding to downloading; and the search cache
built, reused, waited on and pruned. They are chosen to reach every dialect method the
application calls on either brand, but for the one that recognizes a deadlock, which no
request can make happen on demand.

Each answer -- the status, the body, and every message the application logged at
``ERROR`` or above while making it -- is compared with the one recorded for it in
``import_tests/goldens/web_answers.json``, and a mismatch prints the difference and the
statements the request sent. **Both brands must give the recorded answer.** A request
that legitimately answers differently on one brand says why in its ``brands_differ``, and
then has each brand's own answer recorded; the module checks that every such reason is
given and that the two recorded answers do differ, so an excuse cannot outlive the
difference it was written for. A request whose answer depends on what the steps before it
stored comes after them, and a request with a brand-specific answer whose effects would
change a later one comes last.

The answers are recorded from a clean run of the fixture, on MySQL first and then on
PostgreSQL, against the server the suite would use::

    python -m import_tests.tools.make_web_goldens

On MySQL it writes the answers both brands must give, and MySQL's own where the brands
differ. On PostgreSQL it writes PostgreSQL's own, and refuses to write anything if any
other answer differs from the one recorded. Record them again after a change to the
fixture, or to what a listed request answers, and review the difference.

.. _dev_guide_testing_faults:

``OPUS_IMPORT_FAULT`` is set by the suite itself, in the environment of an
``opus_import`` process it starts, to make the import fail on purpose at a named point
and prove it recovers. Its form is ``<site>:<argument>``
(:mod:`opus_import.import_fault`); the import reads it only at the sites that ask for it,
and each site decides what its argument selects. The sites are:

``swap_in``
    Between the fill of a rebuilt table and the rename that swaps it in; its argument is
    a table. ``swap_in:definitions`` stops the dictionary's swap.

``log_error``
    Inside one bundle's import; its argument is a bundle. ``log_error:COISS_2002`` logs
    one error while that bundle is imported and carries on, so the bundle ends ``failed``
    in the bundle registry without the import raising
    (:ref:`dev_guide_import_steps_registry`).

``stall_worker``
    At the start of every task a pool worker computes; its argument is a number of
    seconds. ``stall_worker:600`` holds each worker asleep, so a test can find the pool's
    processes alive and kill the import under them
    (:ref:`dev_guide_import_steps_do_import_pool`).

``fail_worker``
    In the pool worker task holding one index row; its argument is the row, numbered
    from zero. ``fail_worker:12`` fails that task; the import's process meets the failure
    when it reaches the task in index order, having replayed and loaded the tasks before
    it, so a test can see that the failed index leaves none of its rows.

The three ``hold_`` sites take a file's path as their argument. An importer waits at
the site until the file is removed or
:data:`~opus_import.import_processes.HOLD_LIMIT_SECONDS` pass, whichever comes first, so
a test holds importers there however slowly the computer runs, as long as it removes the
file within that limit; an importer that reaches the site after the file is gone does not
wait.

``hold_after_claim``
    After a queue importer's claim of a bundle commits, before it imports the bundle.
    ``hold_after_claim:<path>`` lets a test start several ``opus_import --join``
    processes and know that they hold bundles at the same time
    (:ref:`dev_guide_import_steps_do_import`).

``hold_after_chunk``
    After the first chunk of each bundle's rows commits. ``hold_after_chunk:<path>``
    holds an import mid-bundle, so a test can kill an importer or its lock connection
    there.

``hold_before_lock``
    Between an importer's ``import_process`` insert and its lock.
    ``hold_before_lock:<path>`` lets a test read the importers' table while the row is
    written and not yet committed, for as long as its reads take.

Never set it outside a test.

That plain form is the everyday one -- no coverage, with the three
executed-functions tests skipping because the report they read is not there. Measuring
coverage takes two commands, and under Python 3.12 several times as long;
:ref:`dev_guide_import_fixture` gives both and says when each is wanted.

.. _dev_guide_testing_sql_capture:

Capturing the SQL the import suite sends
----------------------------------------

A change to the import's database layer is held to sending MySQL the statements it sent
before. ``import_tests/tools/sql_capture/`` is how that is shown: it records every
statement a run of ``pytest import_tests`` sends through MySQL's driver, MySQLdb, grouped
by test, and compares two recordings. It hooks that driver alone, so it records a run on
MySQL; there is no counterpart for a run on PostgreSQL.

Record with the plugin, naming an empty directory, and pin the hash seed so that a set of
strings iterates in the same order in this process as it does in the pipeline's
subprocesses, which the suite already pins::

    export PYTHONHASHSEED=0
    export OPUS_SQL_CAPTURE_DIR=/path/to/an/empty/directory
    pytest import_tests -p import_tests.tools.sql_capture.plugin

Compare two recordings; the exit status is 0 when they are equal, 1 when they differ, and
2 when a path is not a directory or records no statement::

    python -m import_tests.tools.sql_capture.compare <before> <after>

**Where it hooks in.** Every statement MySQLdb sends passes through a method of
``MySQLdb.connections.Connection``, which every connection of every process in a run is
an instance of: the pipeline's, Django's and the suite's own. The recording wraps the
cursor's ``execute`` and ``executemany``, which give the statement as written -- its text
with the placeholders, and its parameters -- and every connection method that puts a
command on the wire, ``query``, ``commit``, ``rollback``, ``close`` and the rest. A wire
``query`` that no cursor method made is recorded as its own kind of entry, which is how a
statement that went round the cursor would show. The plugin puts a ``sitecustomize.py``
on ``PYTHONPATH``, so the processes the suite starts -- the pipeline's, its forked workers
and ``manage.py migrate`` -- record too, each to a file of its own, and a statement
carries the test that was running when its process was started.

**What else it records.** A connection's constructor is recorded with its arguments --
host, user, database, options -- except a password, given by keyword or by position,
which is recorded only as given, never its value; so is the password a ``change_user``
call is given. A ``LOAD DATA LOCAL INFILE`` statement is recorded with the file it reads,
read before the statement runs: its SHA-256, its line count and its size, and a compressed
copy under ``infiles/`` in the capture directory, kept once for each content. A process
that ends normally, or through ``os._exit``, writes a last line saying so, so a file
without one is a process that was killed. When the run ends the plugin adds the run's time
window, in UTC and in local time, to ``run.json``.

**What the comparer ignores.** Rows the server returned, and timing, which a recording
never holds; the order in which several connections sent their statements, which is a
race, though the order within one connection is compared; and the values that differ
between two runs of the same code -- process ids, temporary file names, a session's key
and expiry, the order of a set -- which ``import_tests.tools.sql_capture.normalize``
lists with the reason for each. The report counts how often each applied in each
capture.

A time is masked only when it is the clock's: when it falls inside the run's recorded
window, read as UTC or as local time. Its mark keeps what the code chose -- which of the
two zones, a ``datetime`` or text, naive or aware and with which zone, and the text's
layout -- so a naive time that became aware, or a time written in another layout, is a
difference. A time outside the window, such as a date in the data or a cut-off the code
computes, is compared as it was sent, and a capture with no window masks no time at all.
A loaded file's lines are normalized the same way before their digest is compared.

The run's base temporary directory, which the run's paths start with, is not guessed at:
the plugin writes the directory the run used, under every spelling the run may hold
(resolved, and as ``--basetemp`` named it), to ``run.json``, and the comparer replaces
each wherever it appears, in a statement, a parameter or a process's command line. Two
runs given different ``--basetemp`` directories therefore compare equal as they are.

A named lock's name hashes the schema's name and what the lock is for. Every lock
the import takes is named back from the schemas the capture holds, as the schema, its
process id masked, and what the lock is for, so taking a different lock, or the same lock
of another schema, in the same place is a difference. A lock made from anything else --
one of the suite's own -- is numbered by its first use on its connection: a change that
made two such locks one, or one lock two, shows; what the lock was made from does not.

**The tests the scheduler decides.** A few tests start several processes or threads, and
some of what they send is not the same twice. ``import_tests.tools.sql_capture.timing``
names each with the reason, in one of two classes:

* A *polling* test waits for something by asking again and again, or kills a process at
  a moment it does not choose. It is compared statement by statement like any other,
  after removing the polls on an explicit allow-list (``timing.POLLS``) and any
  connection opened for nothing but polls; a stream of a killed process is compared up
  to where it stopped, and must be the start of its partner.
* A *racing* test has importers racing for bundles and for new mult ids, or two
  transactions racing into a deadlock, so which process sends which statement, with which
  ids and in what order, and which transaction ends how, varies. It is compared in a
  bounded form: the set of statement texts; the set of transaction units, each the
  statements of a connection up to and including a ``COMMIT`` or ``ROLLBACK``; and for
  each text the set of distinct parameter lists, after masking the values the race
  chooses (``timing.RACE_COLUMNS``, and the mult id columns of a loaded file). The
  parameters of the texts in ``timing.RACE_PARAMETERS`` are not compared, and a mult
  insert that lost its race and rolled back (``timing.OPTIONAL_UNITS``) may appear on one
  side only. Of two transactions that deadlock (``timing.VICTIM_UNITS``), which one the
  server rolled back is not compared, only that their endings are the same set on both
  sides.

The report lists the tests of each class, how many statements each allow-list entry
removed and each mask or exclusion covered on each side, and what a racing test leaves
uncompared: the order of its units, how many times a statement or unit was sent, the
masked values, the excluded parameters and a deadlock's victim. A difference names the
test, the process and the statements on each side.

.. _running-the-integration-suites:

Running the integration suite
-----------------------------

``integration_tests/`` is what proves that a change did not alter what OPUS returns. It
holds the golden-response API tests, which compare every documented API call's answer byte
for byte, and the live-database tests of the Django apps.

**It needs a database that a real import has populated**, and a few of its tests need the
PDS holdings behind that database as well. `Populating a database to run it against`_ is
how to get one. With ``OPUS_CONFIG`` naming that installation's configuration file::

    pytest integration_tests

**It is not generally runnable.** A real import reads the PDS3 and PDS4 holdings, which
are terabytes on a machine at the Ring-Moon Systems Node; without them there is no
database to run against. A developer working elsewhere runs the other two suites, and
:ref:`dev_guide_import_fixture` is what covers the import pipeline for them.

It runs **serially**, deliberately: every test shares one database, and some of them
empty ``user_searches`` and ``search_results`` between tests, so ``-n`` would have workers
pulling the ground out from under each other.

**It runs on either brand**, whichever the configuration names, against a schema an
import made on that brand. The
application asks its dialect for what differs, and the suite's own brand-specific
plumbing -- the raw SQL a test arranges or reads state with, and the stand-in for a
statement that runs out of time -- is in ``integration_tests/brand.py``. A test that
checks the SQL text a builder returns compares MySQL's text only on MySQL
(``ON_MYSQL``); on PostgreSQL it requires a statement where MySQL's is one and None where
MySQL's is None, since the unit tests under ``tests/`` pin PostgreSQL's text.

Three markers describe what a test reaches for, and ``--strict-markers`` is on, so every
one of them is declared in ``pyproject.toml``:

``integration``
    Applied by ``integration_tests/conftest.py`` to everything it collects.

``holdings``
    Reads a product file out of the holdings tree, not just the database row naming it.

``livetest``
    Queries an OPUS server outside this process, rather than the application in it.

.. _dev_guide_testing_populating:

Populating a database to run it against
---------------------------------------

Two ways, and they do the same work: **by hand**, which is what to use while developing
and what shows what each step does, and **in one command**, which is what the self-hosted
CI job runs. Both need the holdings and a checkout with the distribution installed. By
hand needs a database server of the brand the configuration names, MySQL or PostgreSQL;
the one command needs a MySQL server, since it writes a MySQL configuration of its own.

The scripts divide along the same line, which is why they are in two directories:
``scripts/import/`` holds the wrappers a person runs and answers prompts from, and
``scripts/automated_tests/`` holds the unattended chain, which calls those same wrappers
with the prompts answered for it. Nothing is duplicated between them.

By hand
~~~~~~~

1. **Write a configuration file** naming a test schema -- a name you will recognize as
   disposable -- the holdings roots, and directories for logs, downloads and site data.
   ``opus_config_template`` writes the file to copy; set ``OPUS_CONFIG`` to your copy.
   :ref:`user_guide_installation_configuring` describes every key.

2. **Import the test bundles**::

       ./scripts/import/import_for_tests.sh

   It prints the schema it is about to erase and asks for confirmation before doing
   anything, which is the check that keeps it off a database you meant to keep. It then
   imports a fixed list of bundle sets -- Cassini ISS, UVIS, VIMS and CIRS, Galileo,
   Voyager, Hubble, New Horizons, and the occultation sets -- through
   ``opus_import_all``, with ``[import] importers`` importers at once, which finishes
   the database, and then runs ``manage.py migrate``. Options of ``opus_import_all``
   given to the script are passed on: ``--workers 24 --importers 6`` divides 24 workers
   among six importers. Read ``ERRORS.log`` afterwards
   rather than trusting the exit status: several import steps report failure through
   the log and still exit zero.

3. **Run the suite**::

       pytest integration_tests

   To reproduce what CI measures rather than just what it asserts, run it the way
   ``scripts/automated_tests/opus_run_unittests_coverage.sh`` does -- one serial
   invocation of ``tests/opus_support``, ``tests/opus_app`` and ``integration_tests``
   together, under ``COVERAGE_RCFILE=integration_tests/.coveragerc``. `Two coverage
   configurations`_ says why all three are in one run.

In one command
~~~~~~~~~~~~~~

::

    ./scripts/automated_tests/opus_main_test.sh
    ./scripts/automated_tests/opus_check_coverage.sh

The first does the whole chain unattended: it makes a per-run directory, writes an
``opus.toml`` naming a schema of its own (``opus_test_db_<id>``, from a timestamp), runs
the import with the confirmation answered for it and gates on both the exit status and
``ERRORS.log``, runs the three suites under the integration coverage configuration, then
drops the schema and deletes the directories it made. Nothing it creates outlives it,
which is why it is safe to run on a machine that has a real database on it.

**It is not the coverage gate.** It exits 0 on a run whose coverage is 99%.
``opus_check_coverage.sh`` is the gate, and the self-hosted workflow runs it as a separate
step so that a coverage failure still reaches codecov first -- which is why reproducing CI
locally means running the second command yourself.

Both scripts read their machine's own settings from ``~/opus_runner_secrets``, a file that
is not in the repository. It sets ``OPUS_DB_USER`` and ``OPUS_DB_PASSWORD``, ``TEST_ROOT``
(where the per-run directories go) and ``PDS_HOLDINGS_ROOT`` (the directory holding
``holdings`` and ``pds4-holdings``). Every script that needs one of them exits rather than
continue if it is missing.

The ``opus.toml`` the chain writes asks for ``workers = "max"`` and
``index_workers = "max"``, so the import computes and builds keys at the ceiling of the
cores it counts on the machine running it.

Two coverage configurations
---------------------------

**They measure different things**, and each is gated by exactly one command:

* ``[tool.coverage]`` in ``pyproject.toml`` measures :mod:`opus_support`,
  :mod:`opus_config`, :mod:`opus_import` and :mod:`opus_log_analyzer` -- the Django
  application is not in it. The ``Import Tests`` job runs ``pytest import_tests --cov``
  on MySQL and the ``Import Tests (PostgreSQL 16)`` job runs it on PostgreSQL. Neither
  run reaches the other brand's statements, so neither holds a floor: the ``Import
  Coverage`` job combines the two measurements, and ``fail_under`` is the floor its
  ``coverage report`` has to stay at or above. The executed-functions check runs in the
  MySQL job alone, since it reads the JSON report that job writes and the PostgreSQL job
  writes none. Any one suite measured against this
  configuration reaches less of those four packages, which is why a plain
  ``pytest --cov`` has to pass ``--cov-fail-under=0`` to mean anything.

* ``integration_tests/.coveragerc`` measures ``src/opus_app/apps``,
  ``integration_tests/test_api`` and ``src/opus_support``, and is gated at **100%**. That
  is why ``tests/opus_support``, ``tests/opus_app`` and ``integration_tests`` are run
  together in one invocation: the gate measures what all three reach between them, so
  dropping one deflates the figure rather than failing the run.

It is a separate file rather than another section of ``pyproject.toml`` because
coverage.py ignores ``include`` whenever ``source`` is set, so one merged configuration
would silently corrupt one gate or the other. Select it with ``COVERAGE_RCFILE``.

Running every check
-------------------

``scripts/run-all-checks.sh`` runs everything this repository gates on -- the tests and
every other check -- in parallel by default. It sets ``OPUS_CONFIG`` to the checked-in
dummy configuration itself, so a full run needs nothing but a checkout::

    ./scripts/run-all-checks.sh                 # everything
    ./scripts/run-all-checks.sh -c              # only the code checks
    ./scripts/run-all-checks.sh -d              # only Sphinx, codespell and PyMarkdown
    ./scripts/run-all-checks.sh --mypy          # one check
    ./scripts/run-all-checks.sh -s              # sequentially, for readable output
    ./scripts/run-all-checks.sh --import-tests  # everything, plus the import suite

What it runs, and what each one is configured by:

.. list-table::
   :header-rows: 1

   * - Check
     - Command
     - Configuration
   * - Lint
     - ``ruff check``
     - ``[tool.ruff]`` in ``pyproject.toml``
   * - Format
     - ``ruff format --check``
     - ``[tool.ruff.format]``; the formatter owns layout, so this fails on any
       file you have not run ``ruff format`` over
   * - Types
     - ``mypy``
     - ``[tool.mypy]``, strict over the whole repository
   * - Tests
     - ``pytest``
     - ``[tool.pytest.ini_options]``
   * - Packaging
     - ``pyroma .``
     - the ``[project]`` metadata itself
   * - Security
     - ``bandit -c pyproject.toml``
     - ``[tool.bandit]``
   * - Dead code
     - ``vulture``
     - ``[tool.vulture]`` plus ``vulture_whitelist.py``
   * - Dependency vulnerabilities
     - ``pip-audit --skip-editable``
     - the installed environment; ``OPUS_PIP_AUDIT_IGNORES`` in the script lists the
       accepted advisories, each with its reason
   * - Documentation
     - ``make clean && make html SPHINXOPTS="-W -n"``, from ``docs/``
     - ``docs/conf.py``
   * - Spelling
     - ``codespell``, over the code trees, ``scripts/``, ``.claude/``, ``.github/``
       and the top-level Markdown files
     - ``[tool.codespell]`` plus ``.codespell-dictionary.txt``: typos and British
       spellings, with archive data, goldens and vendored assets skipped
   * - Markdown
     - ``pymarkdown scan``, and ``pymarkdown scan -r .claude/``
     - ``[tool.pymarkdown.*]``

The tests it runs are the holdings-free suite alone; every other check reads files. The
other two suites need a server or a database, so neither is in a default run.

A word codespell flags that is correct where it stands -- an identifier, a PDS code, a
key of the public API -- is marked on its line with ``codespell:ignore <word>``. A term
used across the tree goes in ``ignore-words-list`` instead, with a comment saying what
it is.

``--import-tests`` adds the import suite to whatever else is running -- on its own, to the
full run; alongside another ``--*`` flag, to that selection. It is opt-in because it is the
one check that needs a reachable MySQL or PostgreSQL server, and because it is the
slowest check by far. It uses the bare form, without
coverage, and finds its server itself, from the ``OPUS_TEST_DB_*`` variables or, with
none of those set, from the ``OPUS_CONFIG`` file --
which this script points at ``tests/fixtures/opus_ci.toml`` unless you exported one, and
that file's credentials are dummies. A failure fails the script, like any other check.

Each check has an ``ENABLE_*`` toggle at the top of the script, so one that is not yet
expected to pass can be switched off in one place rather than deleted.
