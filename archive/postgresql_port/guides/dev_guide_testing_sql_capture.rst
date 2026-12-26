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

