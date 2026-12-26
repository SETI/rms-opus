.. _dev_guide_import_running:

Running the Import Pipeline
===========================

The pipeline is one program with one command line. This chapter is the complete
surface: what to set in the environment, every option, what a run prints, how to tell
whether it worked, and what a small run and a full-holdings run each look like.

:ref:`dev_guide_import_overview` is the theory this chapter assumes.

Invoking it
-----------

The distribution installs a console script, and the package has a ``__main__``. The two
reach the same :func:`opus_import.cli.main`::

    opus_import --help
    python -m opus_import --help

``--help`` works with no configuration file, because :func:`~opus_import.cli.main` does
not read one until the arguments have parsed. Everything else needs one.

The environment
---------------

.. list-table::
   :header-rows: 1

   * - Variable
     - Needed for
   * - ``OPUS_CONFIG``
     - Everything but ``--help``. It names the installation's TOML file, and there is
       **no default location**. See :ref:`user_guide_installation` for how to write one.

The pipeline reads one other variable, ``OPUS_IMPORT_FAULT``, which the import suite
sets to make a run fail on purpose at a named point; it is for tests alone
(:ref:`the import's fault sites <dev_guide_testing_faults>`). The database, the holdings roots and the log locations
all come from the configuration file, and the keys it uses are:

.. list-table::
   :header-rows: 1

   * - Configuration key
     - Used for
   * - ``[database] brand``, ``host``, ``database``, ``schema``, ``user``, ``password``
     - The connection :func:`opus_import.importdb.get_db` opens. The user needs to be
       able to create and drop tables.
   * - ``[paths] pds3_holdings``, ``pds4_holdings``
     - The roots ``rms-pdsfile`` is preloaded against.
   * - ``[paths] import_log_dir``
     - Where ``WARNINGS.log`` and ``ERRORS.log`` are written.
   * - ``[import] log_file``, ``debug_log_file``
     - The run's own info and debug logs.
   * - ``[import] bulk_load``, ``scratch_dir``, ``transaction_rows``
     - How the observation rows are written: whether bulk loaded (true by default),
       with ``LOAD DATA LOCAL INFILE`` on MySQL and ``COPY ... FROM STDIN`` on
       PostgreSQL; where MySQL's scratch files go (the system temporary directory by
       default; PostgreSQL writes none); and the most rows to a transaction (100,000 by
       default). See :ref:`dev_guide_import_db_bulk_load`.
   * - ``[import] workers``, ``worker_rows``
     - How the observations of an index are computed: in how many processes (1 by
       default, the import's own process with no pool), and how many index rows one
       worker task covers (500 by default). See
       :ref:`dev_guide_import_running_parallelism`.
   * - ``[import] index_workers``, ``server_tmpdir``
     - How finalization builds the secondary indexes: on how many tables at once (1 by
       default), and in which directory on the MySQL server's host the server sorts
       them (the server's own setting by default; PostgreSQL does not read it). See
       :ref:`dev_guide_import_steps_create_indexes`.
   * - ``[import] cpu_fraction``
     - The ceiling neither ``workers`` nor ``index_workers`` may exceed: the share of the
       cores the import counts that is allowed (0.75 by default). See
       :ref:`dev_guide_import_running_parallelism`.
   * - ``[import] importers``, ``stall_warning_minutes``, ``status_interval_minutes``
     - How ``opus_import_all`` runs a full import: how many importers it starts on this
       computer (4 by default, capped at its total of workers, so one with the default
       ``workers``), how long an importer may
       go without progress before it is reported as stalled (30 minutes by default), and
       how often the totals line is written when the output is not a terminal (5
       minutes by default). See :ref:`dev_guide_import_full_run`.

Configuration values can be overridden for one run without editing the file, with
``--override-db-schema``, ``--override-pds3-data-dir``, ``--override-pds4-data-dir`` and
``--workers``. Importing into a schema other than the one being served is what
``--override-db-schema`` is for, and it is how a production import is done.

.. _dev_guide_import_running_parallelism:

How many processes a run uses
-----------------------------

``[import] workers`` and ``index_workers`` say how much of the computer a run may use.
``workers`` is how many processes compute an index's observations: 1, the default, is
the import's own process with no pool, and a larger count forks a pool of that many for
each index (:ref:`dev_guide_import_steps_do_import_pool`). ``index_workers`` is how many
tables finalization builds keys on at once, each over a connection of its own
(:ref:`dev_guide_import_steps_create_indexes`). Either may be ``"max"``, which asks for
the ceiling.

**No request takes every core**, because the database server or another user may share
the computer. The ceiling is ``max(1, floor(C * cpu_fraction))``, where C is the cores
the process may run on -- its CPU affinity set where the platform has one, so a run
confined by ``taskset`` or a container's CPU set counts only those. ``cpu_fraction`` is greater than 0 and at most 1,
0.75 by default. :func:`opus_config.config.resolve_parallelism` resolves both counts,
and a count above the ceiling is **lowered to it**, so one configuration serves
computers of different sizes; the parallelism line below names each count it lowered
and the number asked for.

``--workers N`` replaces ``[import] workers`` for one invocation, and takes a whole
number of at least 1 or ``max``, held to the same ceiling.

**The first line of every run's log states the parallelism**: the cores detected,
``cpu_fraction``, the ceiling, and the resolved ``workers`` and ``index_workers``, then
any count lowered to the ceiling, as in::

    Parallelism: 8 cores detected, cpu_fraction 0.75, ceiling 6; workers 6, index_workers 1; capped at the ceiling: [import] workers 24

An index with fewer rows than ``[import] worker_rows`` is computed in the import's own
process whatever ``workers`` says, and so is every index on a platform that cannot
``fork``, which the run reports on an info line. The tables, their ids and the log are the
same whatever the number of workers, apart from the ``Parallelism`` line.

.. _dev_guide_import_the_options:

The options
-----------

Every step of a run is switched on by its own option. Nothing happens by default: an
``opus_import`` invocation with no options reads the configuration, preloads the two
holdings roots, connects to the database, and exits having changed nothing.

Aggregates
~~~~~~~~~~

Some options are shorthands that turn several others on. They accumulate rather than
exclude one another, so giving two of them switches on the union.

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Option
     - What it implies
   * - ``--do-it-all``
     - ``--import``, then ``--finalize``, in one invocation.
   * - ``--finalize``
     - The **finalization group**: ``--create-indexes``, the duplicate step and the
       mult step (neither has an option of its own), ``--create-param-info``,
       ``--create-partables``,
       ``--create-table-names``, ``--create-cart``, ``--reset-search-tables`` and
       ``--analyze-tables``. It refuses to run while any bundle in the bundle registry is
       not ``done`` (below).

``--do-it-all`` is the one option that imports and finalizes in one invocation, a
convenience for a small run; everywhere else ``--import`` and ``--finalize`` are
invocations of their own. Its ``--finalize`` refuses as any other does, so a bundle that
failed in its import stops it before the first finalization step. Neither option implies
``--update-mult-info``, ``--validate``, ``--import-dictionary`` or
``--write-schema-version``; those are always asked for by name.

.. _dev_guide_import_running_paths:

Which path an import takes
~~~~~~~~~~~~~~~~~~~~~~~~~~

No option chooses how an invocation that registers or imports bundles writes; the target schema's
state does (:ref:`dev_guide_import_write_paths`), and the import log says which on a line
beginning ``Import path:``, naming the schema and its version:

.. list-table::
   :header-rows: 1
   :widths: 45 55

   * - Target schema
     - Path
   * - No ``schema_version`` row, and none of the secondary keys finalization adds
     - **Fresh import**: an empty schema, or one a fresh import is part way through,
       since a full import runs several invocations, which may run at once. The tables carry only
       the keys a load needs until ``--finalize`` adds the rest once.
   * - One row, of this release's version, ``ready``, with a pending generation
     - **Generation**: the bundles go into the pending generation
       (`Updating a served schema by generation`_). The log line reads ``Import path:
       generation <P>``. The row stays ``ready``, and the web application goes on serving
       the generation it served.
   * - One row, of this release's version, ``ready`` or ``appending``, no switch still
       revertible
     - **Append**: the bundles load into the tables with their keys in place. The row is
       set to ``appending`` before the first bundle, and stays so until
       ``--write-schema-version``.
   * - One row whose last generation switch can still be reverted
     - **Refused**, naming ``--purge-generations``: an append would delete rows the revert
       needs. ``--delete-bundles`` without a pending generation is refused the same way.
   * - A row of another version, more than one row, or a state that is neither
     - **Refused**, with a fatal message naming ``--scorched-earth --yes``: a schema is
       re-imported under the release that will serve it.
   * - No row, but some of the keys finalization adds
     - **Refused**, with a fatal message naming ``--finalize``: its finalization was
       interrupted. ``opus_import --finalize`` on its own completes it, and
       ``--scorched-earth --yes`` starts over.

A refused import changes nothing and exits with failure. On both paths each bundle is
deleted from the observation tables before it is loaded, so importing a bundle again
replaces it. Neither path finalizes on its own: ``--finalize``, ``--validate`` and
``--write-schema-version`` follow as their own invocations, or ``--do-it-all`` runs the
first of them in the same one.

**The bundle registry.** Every invocation that imports bundles registers each of them in
the ``import_bundle`` table before the first one starts, on both paths. Registration
gives a bundle new to the registry the next **bundle number** and an **id range**: the
``obs_general`` ids its observations take, a hundred for each row its primary index
labels declare, starting where the last registered range ends. A bundle already
registered keeps its number and its range, so importing it again gives its observations
the ids they had. Its state is then ``pending``, ``importing`` while it is deleted and
loaded, then ``done``, or ``failed`` when its import failed or logged an error. A bundle
whose import fails stops the invocation, leaving the ones after it ``pending``; one that
only logged an error is recorded ``failed`` and the invocation goes on to the next,
exiting with failure after the last. An append first resumes every bundle the registry
holds that is ``pending`` or ``failed`` and that it neither names nor excludes
(``--exclude-bundles``), in registration order, then imports the ones it names, in the
order named; it logs the bundles it resumes, and apart from them the unfinished ones it
leaves as they are because they are excluded. A bundle left ``importing``
by a process that stopped is not resumed: ``--requeue`` returns it once that process is
known to have stopped. An append with nothing to import leaves a finished schema
``ready``.

**Of two copies of one OPUS ID, finalization keeps the one from the bundle registered
later**, since its range, and so its id, is higher. On a full import that is the later
bundle in import order; importing a bundle again does not change which copy that is.

**Registration refuses what it cannot size.** A bundle OPUS deliberately skips is
logged at debug level as ``Ignoring registration of <bundle>`` and never registered. A
bundle OPUS imports whose primary index file is missing, or whose label declares no row
count, refuses the whole registration, naming the bundle and the label, and nothing is
registered. A PDS4 index OPUS reads has no label, so its own rows are counted instead.
Registration holds a named lock on the schema, so two registrations never hand out overlapping
ranges.

**An unfinished registry is never finalized or marked ready.** While any bundle in the
registry is not ``done``, ``--finalize`` refuses before its first step, and
``--write-schema-version`` refuses to write ``ready``; each refusal is a fatal message
naming every such bundle with its state, and the invocation exits with failure. Import
the bundle again, or remove it with ``--delete-bundles``, which also deletes its
registry row. ``--ignore-errors`` records a bundle that logged errors ``done``, which is
how a debugging run reaches ``ready`` with them.

:ref:`dev_guide_import_steps_do_import` gives the detail.

.. _dev_guide_import_running_selecting_bundles:

Selecting bundles
~~~~~~~~~~~~~~~~~

Bundles are named as positional arguments, comma-separated or space-separated or both.
A *descriptor* is a bundle id (``COISS_2002``), a bundleset name (``COISS_2xxx``), or
one of the shorthands :mod:`~opus_import.bundle_descriptors` recognizes -- ``ALL``,
``CASSINI``, ``COISS``, ``COCIRS``, ``COUVIS``, ``COVIMS``, ``CORSS``, ``VOYAGER``,
``VGISS``, ``VGPPS``, ``VGUVS``, ``VGRSS``, ``GALILEO``, ``GOSSI``, ``HST``,
``HUBBLE``, ``NH``, ``NEWHORIZONS``, ``NHLORRI``, ``NHMVIC`` and ``EBROCC``, matched
without regard to case -- each of which stands for a fixed list of bundlesets and
bundles. A bundle id or bundleset name is matched without regard to case too, and so is
a holdings path to either (``volumes/COISS_2xxx/COISS_2002``). A bundleset stands for
its bundles. Every bundle is carried on as the holdings spell its id, which is how the
bundle registry and the observation tables hold it: ``coiss_2002`` and
``volumes/COISS_2xxx/COISS_2002`` both name ``COISS_2002``, for ``--delete-bundles``,
``--requeue`` and every other option that takes bundles, on either database brand. A
bundle named twice, directly or through a bundleset or shorthand, is acted on once, in
the place it is first named.

``--exclude-bundles`` takes a comma-separated list of descriptors, anything a positional
argument may hold, and leaves out every bundle they name. They are resolved the same
way: ``coiss_2xxx``, ``volumes/COISS_2xxx`` and ``COISS_2xxx/`` each leave out every
bundle of ``COISS_2xxx``, and ``vgpps`` leaves out ``VG_2801``. The exclusion applies
wherever the bundles are used: to importing, to ``--delete-bundles``, ``--requeue`` and
``--register-bundles``, and to the bundles a ``--join`` importer claims
(`Several import processes`_).

Every descriptor, selected or excluded, is resolved as a PDS3 path and then as a PDS4
one, and has to name a bundle or bundleset that exists. **What ``rms-pdsfile`` answers
must be named in the descriptor**: the bundle's name when it answers with a bundle, or
the bundleset's when it answers with a bundleset, has to occur in the descriptor's last
path component, or in the component before it when that one is only a version in lower
case (``GO_0xxx/v1``), compared without regard to case. So a bundle id the holdings lack,
such as ``VG_2899``, which ``rms-pdsfile`` answers with the bundleset it would belong to,
is refused rather than taken as that whole bundleset, and so is a bundle missing from a
category tree (``metadata/COCIRS_0xxx/COCIRS_0010``) or an archive or checksum path to a
bundle (``archives/ASTROM_xxxx/ASTROM_0001``), each answered with a bundleset directory.
``GO_0xxx_v1``, ``GO_0xxx/v1``, ``v1/GO_0xxx``, ``volumes-GO_0xxx``, ``GO_0017_v1`` and
``GO_0xxx/v1/GO_0017`` are all accepted. A version the holdings lack
(``VG_28xx_peer_review``) is answered with the version ``rms-pdsfile`` has. A descriptor
that stands for no bundle is refused too, as an archive or checksum path
(``VG_28xx.tar.gz``, ``checksums/VG_28xx``) does, every file in its directory having a
dot in its name. **Every** bad descriptor is logged before the run exits, so one
invocation reports all of them rather than the first.

Every invocation that reads the holdings validates the descriptors it is given, the
exclusion included, as soon as the holdings are prepared and before it opens the
database, so a bad one changes nothing. It does so whether or not it acts on bundles:
the erase and ``--finalize`` refuse a mistyped ``--exclude-bundles`` as an import does.
The exclusion is applied only by an invocation that acts on bundles: one that names
bundles, ``--join``, or ``--import``, which on an append resumes bundles even when it
names none; any other leaves it unused. An invocation that reads no holdings
(``--check``, the carry-over and the generation commands) refuses ``--exclude-bundles``,
as it refuses bundle descriptors.

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Option
     - Meaning
   * - ``VOL_DESC,VOL_DESC...`` (positional)
     - The bundle descriptors to act on.
   * - ``--exclude-bundles VOL_DESC,...``
     - Bundle descriptors whose bundles are left out of importing, resuming,
       deleting, requeueing, registering and a ``--join`` importer's claims.

Database selection
~~~~~~~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Option
     - Meaning
   * - ``--read-only``
     - Do not modify or create any SQL table. Every mutating statement is logged
       instead of executed.
   * - ``--override-db-schema SCHEMA``
     - Use this schema rather than the configured one.
   * - ``--override-pds3-data-dir DIR``
     - Use this PDS3 holdings root rather than the configured one.
   * - ``--override-pds4-data-dir DIR``
     - Use this PDS4 holdings root rather than the configured one.
   * - ``--dont-use-shelves-only``
     - Read the real volumes and bundles rather than the ``rms-pdsfile`` shelves.
       Without it a run calls ``use_shelves_only()`` on both ``Pds3File`` and
       ``Pds4File`` and ``require_shelves(True)`` on ``Pds3File``.

Import steps
~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Option
     - Meaning
   * - ``--import``
     - Import the named bundles, on the path the schema's state chooses. Each bundle is
       deleted from the observation tables first, so importing it again replaces it.
   * - ``--register-bundles``
     - Register the named bundles in the bundle registry, in the order named, and import
       nothing. A bundle already registered keeps its number, its range and its state;
       on an append that adds a bundle, the schema is set to ``appending``.
   * - ``--join``
     - Import bundles from the bundle registry, the largest ``pending`` first, until none
       is ``pending``; several processes may run at once (`Several import processes`_).
       Named bundles limit the ones claimed. Refused with any option that erases,
       deletes, registers or finalizes, and with ``--ignore-errors`` and
       ``--read-only``.
   * - ``--requeue``
     - Return the named ``failed`` or ``importing`` bundles to ``pending``, after
       deleting their rows. Naming any other bundle refuses the whole invocation, which
       then changes nothing, and so does naming an ``importing`` bundle a queue importer
       holds, which recovery returns (`How an importer is known to be alive`_). Naming
       any other ``importing`` bundle states that the process that claimed it has
       stopped. Each bundle is held while its rows are deleted, so one another process
       takes first is left to it, with nothing deleted.
   * - ``--delete-bundles``
     - Delete the named bundles' rows from every observation table, and their bundle
       registry rows, before any bundle is imported. A ``ready`` schema of this release's
       version is set to ``appending`` first, and needs the closing invocations again.
       With a pending generation it retires the bundles' rows in it instead
       (`Updating a served schema by generation`_).
   * - ``--scorched-earth``
     - Drop every table the import creates in the schema, leaving Django's own
       ``django_*`` and ``auth_*`` tables
       (:ref:`which tables, in which order <dev_guide_import_steps_scorched_earth>`) --
       before any other step. Requires ``--yes``. **This deletes all existing data.**
   * - ``--yes``
     - Confirms ``--scorched-earth``. Giving either without the other is a fatal
       argument error, checked before the database is opened. ``opus_import`` never
       prompts.
   * - ``--analyze-tables``
     - Settle every ``obs_`` table and the mult tables for reading, after the
       auxiliary, cart and search tables are created: on MySQL ``ANALYZE TABLE``
       recomputes each table's key distribution, and on PostgreSQL ``VACUUM (ANALYZE)``
       marks its pages all-visible and recomputes its statistics
       (:ref:`dev_guide_import_db_brand_statements`).

Parallelism
~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Option
     - Meaning
   * - ``--workers N``
     - Compute each index's observations in ``N`` processes, or ``max`` for the ceiling;
       replaces ``[import] workers``. A count above the ceiling is lowered to it
       (:ref:`dev_guide_import_running_parallelism`).

Import behavior
~~~~~~~~~~~~~~~

These change what the import does with awkward data rather than which steps run.

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Option
     - Meaning
   * - ``--ignore-errors``
     - Record a bundle ``done`` in the bundle registry even when it logs errors, so
       that ``--finalize`` and ``--write-schema-version`` accept it; go on past a
       bundle whose import failed; let a finishing step's failure leave the schema
       marked ready; and substitute made-up values where a real one cannot be
       determined -- an unknown target name becomes ``OTHER`` rather than dropping the
       observation. **The result is wrong on purpose**; it is a debugging aid.
   * - ``--force-metadata-index``
     - Require a metadata index file and fail when none is available.
   * - ``--no-row-files``
     - Do not use the metadata row files to decide whether an index or summary file
       belongs in ``obs_files``.
   * - ``--fake-images``
     - Pretend a browse image exists when the real file is missing.
   * - ``--ignore-missing-images``
     - Do not warn about a missing browse image.
   * - ``--ignore-geo-mismatch``
     - Do not warn when a gridless geometry column's minimum and maximum disagree.
   * - ``--report-missing-ring-geo``
     - Report observations that should have ring geometry and do not.
   * - ``--report-missing-sky-geo``
     - The same for sky geometry.
   * - ``--report-inventory-mismatch``
     - Report a disagreement between the inventory file and the surface geometry
       tables.
   * - ``--report-empty-products``
     - Report products ``rms-pdsfile`` returns under an empty key.
   * - ``--suppress-mult-messages``
     - Leave out the import's messages about reading a mult field and adding a value
       to one.

Auxiliary tables and other steps
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Option
     - Meaning
   * - ``--create-indexes``
     - Add every key the table schemas declare and an observation table lacks: the
       secondary keys a fresh import leaves for finalization. Different tables build at
       once over ``[import] index_workers`` connections; the foreign
       keys follow, one at a time. It does nothing on a schema that has them all. See
       :ref:`dev_guide_import_steps_create_indexes`.
   * - ``--create-param-info``
     - Build ``param_info`` beside the live table and swap it in. With a pending
       generation it is built from that generation and left as ``param_info__new`` for
       the switch, and so are the two below.
   * - ``--create-partables``
     - Build ``partables``, the same way.
   * - ``--create-table-names``
     - Build ``table_names``, the same way.
   * - ``--update-mult-info``
     - Write the table schemas' ``mult_options`` lists and ``mult_overrides`` over the
       stored ``mult`` rows, and rank the fields they change again. No stored row's id
       or value changes: a list entry that disagrees with a stored row is an error, and
       then nothing is written and the invocation exits with failure. The code-only
       deploy runs it
       (:ref:`dev_guide_import_steps_do_update_mult_info`).
   * - ``--create-cart``
     - Drop and recreate the empty ``cart`` table. It needs ``obs_general``, and on a
       schema without one it logs an error and creates nothing. With a pending generation
       it is refused, and ``--finalize`` leaves the cart alone.
   * - ``--reset-search-tables``
     - Drop and re-create the web application's search tables, ``user_searches`` and
       ``search_results``, empty from their schema files, then empty the web
       application's cache (:ref:`dev_guide_import_steps_do_django`). If emptying the
       cache fails, the step fails. Without memcached there is no shared cache to empty,
       and each web worker keeps its own until it is restarted.
   * - ``--carry-over-sessions-from SCHEMA``
     - Replace the target schema's ``django_session`` and ``cart`` rows with SCHEMA's:
       in one transaction, both tables are emptied, then SCHEMA's unexpired sessions that
       own a cart row are copied, and each of its cart rows whose session was copied and
       whose observation the target holds, matched by ``opus_id``, under the target's
       ``obs_general_id``. SCHEMA's two tables are read before anything is written, and a
       failure leaves the target's tables as they were. The log counts the rows copied and the cart
       rows dropped. It reads no holdings, and is refused with any other step, with
       bundles, with ``--read-only``, and when SCHEMA is the target schema (after
       ``--override-db-schema``, in any case). ``deploy_new_code_and_database.sh`` runs it while the
       web service is stopped (:ref:`user_guide_deployment_carry_over`).
   * - ``--validate``
     - Validate the imported tables. A check that logs an error keeps the invocation
       from marking the schema ready, and makes it exit with failure. With a pending
       generation it is refused until ``--finalize`` has succeeded on it, checks what the
       update wrote, and marks the generation ``validated`` when every check passes. With
       none pending it checks the generation the site serves, leaving out the
       observations a switch retired until the purge deletes them
       (:ref:`dev_guide_import_steps_do_validate`).
   * - ``--import-dictionary``
     - Rebuild ``contexts`` and ``definitions`` from scratch. It runs after every step
       above.
   * - ``--write-schema-version``
     - Mark the schema finished: write its ``schema_version`` row, this release's
       version in the ``ready`` state, which the web application and both deploy
       scripts require (:ref:`user_guide_deployment_schema_version`). It runs last, and
       is the last step of every sequence that finishes a database, and changes an
       append's ``appending`` to ``ready``. It never changes a version the schema already
       records: over another version it logs an error and **exits non-zero**, leaving the
       row alone. It refuses the same way while any bundle in the bundle registry is not
       ``done``. With a pending generation it writes neither the version nor the state:
       it marks the generation ``ready`` to switch, and refuses unless ``--validate`` has
       passed on it.
   * - ``--begin-generation``, ``--switch-generation``, ``--purge-generations``,
       ``--abandon-generation``, ``--revert-generation``
     - The commands of an update by generation
       (`Updating a served schema by generation`_). Each runs alone and reads no
       holdings. A refused command changes nothing and exits with status 3, which
       ``promote_generation.sh`` tells from a command that stopped part way.
   * - ``--require-pending-generation``
     - Refuses, writing nothing, unless the invocation registers as a writer of the schema
       and the schema has a pending generation when it does, and exits with status 3. The
       registration reads the version row again under the generation lock and holds off
       every generation command from then on, so the answer cannot change before the
       writes; an invocation that registers no writer is refused, since it has only the
       row it read as it started.
       ``run_incremental_opus_update.sh`` gives it to every invocation after
       ``--begin-generation``, so an ``--abandon-generation`` run between two of them
       leaves the next writing nothing rather than the served rows.
   * - ``--check <action>``
     - Says whether an action would be refused, on a read-only connection, writing
       nothing: ``serve``, whether this release would serve the schema
       (:func:`~opus_import.schema_version.served_schema_version_problem`, the web
       application's rule); ``switch`` and ``revert``, whether ``--switch-generation`` or
       ``--revert-generation`` would be refused; and ``continue``, whether an import could
       write into the pending generation without ``--begin-generation``, which requires
       one; and ``rebuild``, whether the served auxiliary tables could be rebuilt in
       place, refused while a generation is pending
       (:func:`~opus_import.steps.do_generation.generation_problem`). It exits 0 when
       the action would run, and status 3 when it would be refused, logging the reason at
       the info level, so a refusal writes nothing into ``ERRORS.log``; an unreadable
       schema exits otherwise. It runs alone. The deploy chain asks it before it acts
       (:ref:`user_guide_deployment_checks`).

.. _dev_guide_import_running_generations:

Updating a served schema by generation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

An update changes some bundles of the schema the site serves, without a full import and
without showing a request a partial observation set. It writes the bundles into the served
schema as a pending **generation**, which the ``obs_general`` view hides until it is
switched in whole (:ref:`dev_guide_import_generations`). The invocations, each its own
process, in order:

.. list-table::
   :header-rows: 1
   :widths: 35 65

   * - Invocation
     - What it does
   * - ``--begin-generation``
     - Starts the pending generation, one above the served one, on a ``ready`` schema of
       this release's version, after re-creating the ``obs_general`` view to show only the
       served generation. Refused while a generation is pending, naming
       ``--abandon-generation``, and while the last switch can still be reverted, naming
       ``--purge-generations``.
   * - ``--import <bundles>``
     - Imports the bundles into the pending generation. A bundle's rows of earlier
       generations are retired, not deleted; it is registered afresh, with a number and an
       id range after every existing one, so a re-imported bundle wins every duplicate
       OPUS ID against an unchanged bundle.
   * - ``--delete-bundles <bundles>``
     - Retires the bundles' rows in the pending generation, and deletes the rows it added.
   * - ``--finalize``
     - Works on the pending generation: the duplicate step compares its rows only, and
       retires a losing row an earlier generation added; the auxiliary tables are built
       into their ``__new`` tables and left there. The mult step, the cart and the search
       tables' reset do not run. The generation is ``finalized`` once every step succeeds.
   * - ``--validate``
     - Refused unless the generation is ``finalized`` or ``validated``. It checks what the
       update wrote rather than the whole schema: the observations the generation added
       and their rows, and the filters they carry against every observation the
       generation shows. It reads ``param_info__new``, the description finalization built
       for the switch to serve, and skips the check for nullable columns that hold no
       NULL (:ref:`dev_guide_import_steps_do_validate`). It marks the generation
       ``validated`` when every check passes.
   * - ``--write-schema-version``
     - Refused unless the generation is ``validated``; marks it ``ready`` to switch.
   * - ``--switch-generation``
     - Run while the web service is stopped (``promote_generation.sh``). Refused unless
       the generation is ``ready``. It swaps the auxiliary tables in, keeping the live
       ones as ``__prev``; points every cart row at the new generation's row with the same
       OPUS ID, or deletes it when there is none; resets the search tables and flushes
       the cache; re-creates the ``obs_general`` view to show the generation; and last,
       serves the generation and marks the switch revertible. Each
       step finds out whether it has run, so running it again completes an interrupted
       switch.
   * - ``--purge-generations``
     - Run after the switch, while the site serves. It first drops the ``__prev``
       auxiliary tables, which makes the switch irreversible, then deletes the rows no
       served generation shows, re-creates the view with no condition, and only then
       clears ``revertible``; last it deletes the values only the deleted rows used and
       settles the tables (``--analyze-tables``). Refused while a revert has stopped
       part way. One that stopped part way refuses the revert, the begin and every
       rebuild of the served auxiliary tables or the cart until it is run again, which
       finishes it.
   * - ``--abandon-generation``
     - Throws an unswitched pending generation away: the rows it added go, the rows it
       retired come back, and the schema is as it was before ``--begin-generation``.
       Refused while a switch of the generation, or a revert of that switch, has stopped
       part way, as is every write to the generation.
   * - ``--revert-generation``
     - Run while the web service is stopped, after a switch and before the purge starts: serves
       the previous generation again, auxiliary tables included, points the cart back at
       it, and leaves the reverted one pending and ``ready``, to abandon or to switch
       again. A cart row the switch deleted, because the new generation has no
       observation with its OPUS ID, is not restored. It also undoes a switch that stopped
       part way.

Each generation command holds a named lock on the schema while it runs, and
is refused while another holds it. Every invocation that writes a schema with a version
row -- the pending generation or the served rows: an import, a registration, a requeue, a
delete, ``--finalize``, ``--create-indexes``, ``--create-param-info``,
``--create-partables``, ``--create-table-names``, validation or the stamp, and the
recovery of a lost importer's bundle -- records itself in
``import_process`` with a lock of its own, while briefly holding the generation lock, and
a generation command is refused while any of them runs, so no generation is begun under a
plain append. It reads the version row again under that lock, and is refused when the
served or the pending generation is not the one it started by; a pending state it then
cannot record, the generation being gone, fails the invocation. An invocation that erases
the schema first, or is read-only, records nothing. ``--finalize``, ``--validate`` and
``--write-schema-version`` write the pending generation alone: each is refused while
another invocation writes it, and every other writer of it is refused while one of them
runs, so the state each records describes rows nothing else changed meanwhile.
``schema_version.pending_state`` records how far the pending generation has got:
``writing`` again whenever anything writes it, and from the start of an abandon, so a
generation written after its stamp, or part deleted, is never switched in.

``run_incremental_opus_update.sh`` runs the invocations from ``--begin-generation``
through ``--write-schema-version`` against the served schema, ``--import`` only when it
names bundles to import and ``--delete-bundles`` only when it names bundles to drop, and
``promote_generation.sh`` runs the switch
(:ref:`user_guide_deployment`).

Logging and diagnostics
~~~~~~~~~~~~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Option
     - Meaning
   * - ``--log-sql``
     - Log every SQL statement as well.
   * - ``--no-log-pdsfile``
     - Do not log ``rms-pdsfile``'s own output.
   * - ``--log-info-limit N``
     - Suppress info messages past this many. The run continues; only the logging stops.
       ``-1``, the default, means no limit.
   * - ``--log-debug-limit N``
     - The same for debug messages.
   * - ``--log-suppress-traceback``
     - Omit tracebacks from exception reports.
   * - ``--profile``
     - Run under :mod:`cProfile` and log the cumulative statistics and callers at the
       end.
   * - ``--timing-json PATH``
     - When the run exits normally or through ``sys.exit`` (not when a signal kills it),
       write one JSON object to ``PATH`` mapping each step the run performed to its
       wall-clock seconds, plus ``total``. The steps are named as
       :meth:`~opus_import.context.ImportContext.timed` records them: each phase of
       :func:`~opus_import.steps.do_import.do_import_steps` (``scorched_earth``,
       ``delete_bundles``, ``register_bundles``, ``import``), ``delete_bundle:<bundle>`` and
       ``import_bundle:<bundle>`` for each bundle, each table's and each statement's key
       build (``create_indexes:<table>``, ``create_indexes:<table>:<keys>``), and the
       auxiliary, analyze, validation, cart and dictionary steps under their option's
       name with underscores for dashes (``create_param_info``, ``analyze_tables``,
       ``validate``); ``grep -n "ctx.timed("
       src/opus_import`` lists every name. It is written for the benchmark harness
       (:ref:`dev_guide_benchmarks`), which reads it.

.. _dev_guide_import_what_a_run_does:

What a run does, in order
-------------------------

:func:`opus_import.cli.main` is short, and reading it is the quickest way to see the
whole shape. It:

1. Parses the arguments and expands the two aggregates.
2. Reads the configuration -- **after** parsing, so ``--help`` needs none.
3. Builds a ``pdslogger.PdsLogger`` and the run's
   :class:`~opus_import.context.ImportContext`, and attaches the five log destinations
   described below.
4. Installs a warning handler that collects Python warnings onto the context.
5. Resolves ``workers`` and ``index_workers`` against the ceiling, lowering either that
   is above it, and logs the ``Parallelism`` line, which names each count lowered
   (:ref:`dev_guide_import_running_parallelism`).
6. Rejects ``--scorched-earth`` without ``--yes``, ``--yes`` without
   ``--scorched-earth``, ``--join`` with any option it is refused with, and
   ``--carry-over-sessions-from`` with any other step or naming the target schema, each
   with a fatal message and a non-zero exit.
7. Configures ``rms-pdsfile`` -- shelves-only unless ``--dont-use-shelves-only`` -- and
   preloads both holdings roots, unless the invocation carries sessions over or runs a
   generation command, neither of which reads holdings. The ``rms-pdsfile`` logger is
   attached *after* the
   preload, so the preload's own debug output stays out of the run's log.
8. Opens the database through :func:`opus_import.importdb.get_db`, exiting non-zero if
   the connection fails.
9. Chooses the import's path when the invocation registers or imports bundles and
   erases nothing first, exiting non-zero if the import is refused
   (:ref:`dev_guide_import_running_paths`).
10. Runs :func:`opus_import.steps.do_import.do_import_steps` -- the erase under
    ``--scorched-earth``, then ``--delete-bundles``, then ``--requeue``, then the
    registration and the import, or the queue under ``--join`` -- exiting non-zero if it
    returns False.
11. Under ``--finalize``, refuses with a fatal message and a non-zero exit, before any
    finalization step, while any bundle in the bundle registry is not ``done``.
12. Runs ``--create-indexes``, then, under ``--finalize``, the duplicate step and the
    mult step (:ref:`dev_guide_import_steps_do_finalize_mult`).
13. Builds the auxiliary tables that were asked for, in the order ``param_info``,
    ``partables``, ``table_names``, then runs ``--create-cart`` and
    ``--reset-search-tables``, then ``--analyze-tables``.
14. Runs ``--update-mult-info``, then ``--validate``, then ``--import-dictionary``.
15. Runs ``--write-schema-version``, exiting non-zero if it refuses: when a finishing
    step of the same invocation failed, when a bundle in the registry is not ``done``,
    or when the schema holds another version.

Any exception that reaches the top is logged as fatal -- with its traceback unless
``--log-suppress-traceback`` -- and the run exits non-zero. :exc:`SystemExit` and
:exc:`KeyboardInterrupt` deliberately propagate rather than being caught.

.. _dev_guide_import_logs:

The logs
--------

A run writes to five places:

.. list-table::
   :header-rows: 1
   :widths: 35 65

   * - Destination
     - Contents
   * - Standard output
     - Everything, as it happens.
   * - ``[import] log_file``
     - Info level and above. The file name has the run's date and time appended before
       the extension, so a run never overwrites an earlier one. An importer
       (``opus_import --join``) appends ``_join_<host>_<pid>`` after them as well, so
       several importers started in the same second write files of their own.
   * - ``[import] debug_log_file``
     - Debug level and above, dated the same way.
   * - ``WARNINGS.log`` in ``[paths] import_log_dir``
     - Every warning. Appended to rather than rotated.
   * - ``ERRORS.log`` in ``[paths] import_log_dir``
     - Every error. Appended to rather than rotated.

Every message produced while a bundle is being imported carries the bundle, index row
number and primary file specification the run was on when it was produced, so a line read
out of a log names the observation that caused it. Messages from before the first bundle,
and from the steps that run over the whole database, carry none of it. A message made in
a pool worker is written by the import's own process, with the position the worker was
at, where the serial loop would have written it, so the log reads the same whatever
``[import] workers`` is.

.. _dev_guide_import_verifying:

Verifying that a run succeeded
------------------------------

**The exit status is not sufficient.** A non-zero status means the run stopped or a step
failed. An error logged while a bundle is imported stops the import of bundles and makes
the invocation exit with failure. Every finishing step -- each step of the finalization
group (the duplicate and mult steps among them), ``--update-mult-info``, ``--validate``
and ``--import-dictionary`` -- fails when it reports failure, logs an error or fatal
message while it runs (the database layer's included), or, for
``--reset-search-tables``, cannot empty the cache; a failed finishing step makes the
invocation exit with failure, once its other steps have run, and keeps it from marking
the schema ready. ``--ignore-errors`` overrides all of these, so under it the errors are
in the log alone. The log is the gate either way.

The check that matters is, with ``<import_log_dir>`` standing for the directory that
``[paths] import_log_dir`` names::

    test ! -s <import_log_dir>/ERRORS.log

It is an error-level gate. Because ``ERRORS.log`` is appended to rather than rotated,
truncate or move it before a run whose result you are going to judge this way, and read
``WARNINGS.log`` too: ``--validate`` reports some of what it finds below error level.

``WARNINGS.log`` is worth reading too, but a clean run can have warnings: an index that
legitimately names files OPUS does not import produces one, and so does an observation
whose supplemental metadata is missing. The mini-holdings suite keeps a reviewed
whitelist of the warnings a good run produces; see :ref:`dev_guide_import_fixture`.

Two more checks are worth making after a production import:

* **Row counts.** Compare ``obs_general`` in the new schema against the one being
  served, by hand.
* **The auxiliary tables.** A column with no ``param_info`` row is invisible in the
  user interface however much data was written into it, and a table with no
  ``table_names`` row has no "Constraints" section at all.

.. _dev_guide_import_small_run:

A small run
-----------

One volume, into a scratch schema, is what to do while developing::

    export OPUS_CONFIG=/path/to/opus.toml
    opus_import --override-db-schema opus_scratch --do-it-all COISS_2002

``--do-it-all`` imports the named bundles, then runs ``--finalize``: the secondary keys,
one copy of each OPUS ID, and the auxiliary tables. Into an empty schema the import is a
fresh one. Add ``--import-dictionary`` if the
tooltips matter to what you are testing. The web application serves the schema only once
it has its version row, so finish with::

    opus_import --override-db-schema opus_scratch --write-schema-version

To redo only part of a failed run, name the steps individually. Every import deletes
each bundle before it writes it, so a failed bundle is imported again by naming it, and
``--finalize`` refuses until it has been::

    # COISS_2002 failed partway through; import it again, then finish
    opus_import --override-db-schema opus_scratch --import COISS_2002
    opus_import --override-db-schema opus_scratch --finalize

An interrupted ``--finalize`` is completed by running ``--finalize`` again.

Once the schema is ready, importing into it again is an append, which adds bundles or
replaces them; the schema is ``appending``, and refused by the web application, until
the closing invocations have run::

    opus_import --override-db-schema opus_scratch --import COISS_2003
    opus_import --override-db-schema opus_scratch --finalize
    opus_import --override-db-schema opus_scratch --validate
    opus_import --override-db-schema opus_scratch --write-schema-version

To see what a run *would* do without touching anything::

    opus_import --read-only --do-it-all COISS_2002

**Without holdings**, the pipeline can still be exercised end to end against the
checked-in mini-holdings fixture, which needs a MySQL or PostgreSQL server and nothing else::

    pytest import_tests

:ref:`dev_guide_import_fixture` describes what that covers and what it cannot.

.. _dev_guide_import_full_run:

A full-holdings run
-------------------

A complete import is long -- less than an hour on either brand, with six importers
sharing 24 workers on the Ring-Moon Systems Node's development workstation -- and it
replaces everything a user sees, so it is done into a new schema and switched over
afterwards rather than in place.

The sequence itself is an installed command, :mod:`opus_import.import_all`, run as
``opus_import_all``. With no step named it is the **coordinator**, which runs the whole
import on one computer; its tracking, recovery and table are
:mod:`opus_import.coordinator`:

1. **Prepare.** It registers every bundle the bundle sets expand to, in the order a full
   import takes them, as one ``opus_import --register-bundles`` invocation. Registering
   the whole list first is what fixes every bundle's number and id range, and so every
   observation's id, the same way on every run. ``--sets`` registers the bundles its
   comma-separated descriptors name instead.
2. **Divide.** ``--workers N`` is the total of worker processes on this computer, from
   ``[import] workers`` when it is not given, so the default is 1. A total above the
   ceiling (`How many processes a run uses`_) is lowered to it.
   ``--importers M`` (``auto``, the default, reads ``[import] importers``) is capped at
   N, and N is divided among the M importers as evenly as whole numbers allow: the first
   ``N mod M`` take one more. Each importer is one ``opus_import --join --workers <share>``
   process (`Several import processes`_).
3. **Track.** Every few seconds, and as soon as one of its own importers exits, it reads
   the bundle registry and ``import_process``. On a
   terminal it redraws a table: a totals line (bundles done, importing, pending and
   failed; rows done of the estimated total; time elapsed; and the remaining time,
   estimated from the row rate it has observed), then one line per running importer on
   any computer (host and process id, bundle, rows done of the bundle's estimate, time
   in the bundle, time since its last progress). A bundle's estimate is the rows its
   primary index labels declare, which its import can exceed (a COVIMS index row can be
   both a visible and an infrared observation) or fall short of; so the estimated total
   counts the rows a done or failed bundle wrote, and the larger of its estimate and its
   rows so far for any other. Without a terminal it writes a line per
   finished bundle and the totals line every ``[import] status_interval_minutes``. An
   importer alive but with no progress for ``[import] stall_warning_minutes`` is reported
   as stalled, and never stopped.
4. **Recover.** An importer whose lock is free while its row says ``running`` is lost
   (`How an importer is known to be alive`_). Its bundle's rows are deleted, its
   ``losses`` counted, and it goes back to ``pending``; at its second loss it is
   ``failed`` instead, since a bundle that kills its importer twice would loop. The
   coordinator keeps up to M importers of its own running while bundles are ``pending``
   that they may claim, beyond the ones its idle importers are about to take. An
   importer exits cleanly only once it finds nothing it may claim, so a bundle
   ``pending`` both when one started and when it exited cleanly is taken as one the
   importers here may not claim (``--sets``, ``--exclude-bundles``), and nothing is
   started for it; when such bundles are all that is left and nothing runs anywhere,
   one more round is started for them before the run stops naming them. Once
   :data:`~opus_import.coordinator.FAILED_STARTS_ALLOWED` importers in a row exit with
   failure before claiming anything, no more are started. A pass whose reading of the
   database fails is logged, and the next opens a new connection; once readings have
   failed for :data:`~opus_import.coordinator.DATABASE_OUTAGE_SECONDS` in a row the
   coordinator stops, leaving its running importers to finish, and a rerun resumes.
5. **Finish.** Once no bundle is ``pending`` or ``importing`` and no importer anywhere is
   alive, it runs ``--finish`` (below). If a bundle failed, it exits with failure
   instead, naming each failed bundle with its importer's log, and leaves the schema
   unfinalized; after the fix, ``opus_import_all --requeue <bundle>`` and a rerun import
   only those.

The coordinator's first line states the division, as in::

    Parallelism: 30 cores detected, cpu_fraction 0.8, ceiling 24; workers 24 in all, importers 6, workers per importer 4, 4, 4, 4, 4, 4

Every event the coordinator reports (an importer started or exited, a bundle recovered
or finished, a stall, an interrupt, the reason the run stopped) goes to its own log,
``opus_import_all_<time>.log`` in ``[paths] import_log_dir``, and the events of the
run's end are printed after the terminal's last redraw, so the failed bundles and their
importers' logs are on the screen when it exits. Each
importer writes its own logs, named after its computer and process id
(:ref:`dev_guide_import_logs`).

**Interrupts.** The first Ctrl-C (SIGINT) drains: every importer finishes its bundle and
claims nothing new, and the coordinator exits with failure without finalizing. A second
aborts: every importer deletes its bundle's rows, returns it to ``pending``, and exits;
an importer still reading the holdings, before it has recorded itself in
``import_process``, holds nothing and stops where it is. Later interrupts do not
interrupt the abort. Either way, running ``opus_import_all`` again resumes. The importers run in process
groups of their own, so a terminal's Ctrl-C reaches the coordinator alone, which passes
it on; under ``nohup``, ``kill -INT <coordinator>`` does the same.

The steps also run alone when named:

``--prepare``
    The registration above, which with ``--scorched-earth`` erases first.

``--join``
    Starts ``--importers`` importers on this computer (1 when not given) dividing its own
    ``--workers`` under its own ceiling, tracks and recovers them as the coordinator
    does, and exits once they have; it never prepares or finishes. Run with an
    ``OPUS_CONFIG`` naming the same database server, schema and holdings, it is how
    another computer joins a running import, and it can join or leave at any time; the
    coordinator shows its importers and waits for them before finishing. ``--sets``
    limits the bundles its importers claim.

``--finish``
    Runs ``opus_import --finalize``, ``--import-dictionary``, ``--validate`` and
    ``--write-schema-version``, each as its own invocation. Before the first it reads the
    registry, and while any bundle is ``pending``, ``importing`` or ``failed`` it refuses,
    naming each with its state and, for a ``failed`` or ``importing`` one, the
    ``opus_import_all --requeue <bundle>`` that returns it to the queue. It is not
    ``opus_import --finalize``, which is the finalization group alone.

``--requeue <bundles>``
    Returns ``failed`` bundles, and ``importing`` ones no queue importer holds, to
    ``pending`` after deleting their rows, through ``opus_import --requeue``. An
    ``importing`` bundle a queue importer holds is refused, alive or not: once its lock
    is free, recovery returns it, which the coordinator does and ``--status --recover``
    does on demand.

``--status``
    Prints the coordinator's table from any computer, reading only; ``--watch`` redraws
    it every few seconds until interrupted, and ``--recover`` first recovers lost
    importers, as a coordinator would. Each reading sees the tables as they are, so a
    watch started before the import created them shows them once it has. A reading that
    fails, as one does while a rerun drops the tables, is reported on standard error: a
    single ``--status`` exits with failure, and a watch reads again on a new connection.

**Nothing is erased unless asked for.** ``opus_import_all --scorched-earth`` asks for
confirmation naming the schema, then runs the registration as
``opus_import --scorched-earth --yes --register-bundles ...``: one invocation that erases
every OPUS table and then registers, so the import starts from a schema holding no OPUS
table. Being one invocation, it validates the descriptors it registers and the ones
``--exclude-bundles`` names before it erases anything (`Selecting bundles`_), whether
the descriptors are the bundle sets or ``--sets``, so a bad one ends the run with the
schema untouched. ``--yes`` answers that confirmation and is refused without
``--scorched-earth``.
Without it, running ``opus_import_all`` again after an interruption registers nothing
new and imports only what is not ``done``.

**Other options are passed on.** An option ``opus_import_all`` does not define is added
to the ``opus_import`` invocations that import -- the registration, with its erase, and
every importer -- and to no other: ``--finish`` and ``--requeue`` run without it. Those read the
holdings too (every invocation does but ``--check``, the carry-over and the generation
commands), at
the roots the configuration names, so a holdings option such as
``--override-pds3-data-dir`` reaches the importers and not them, and the configured roots
have to be readable for the database to be finished.
``opus_import --exclude-bundles`` and ``--dont-use-shelves-only`` reach a run this way.
Each of those invocations validates ``--exclude-bundles`` before it opens the database
(`Selecting bundles`_), so an exclusion that names no bundle or bundleset ends the run
at the registration, before its erase when there is one, and nothing is erased,
registered or imported.
``--override-db-schema`` is ``opus_import_all``'s own option, and every invocation it
runs carries it, the closing ones included.

``opus_import_all --dry-run`` prints, without connecting to the database or reading the
holdings, what the same arguments would run: the division, whether it erases, the bundle
descriptors it registers in import order, each importer's ``opus_import --join`` command
line, and the invocations ``--finish`` runs; with a step named, that step alone. It
reads the configuration file, for the ceiling and the defaults. For six importers of
four workers each, on a computer whose ceiling allows 24 (30 cores at a
``cpu_fraction`` of 0.8, for one)::

    opus_import_all --override-db-schema opus3_new --importers 6 --workers 24 --dry-run

:ref:`user_guide_installation_full_import` is the operator's account of it.

Several import processes
~~~~~~~~~~~~~~~~~~~~~~~~

An importer is one ``opus_import --join`` process. Several, on one computer or several,
can import into one schema at once; the coordinator and ``opus_import_all --join`` start
and track them, and they can also be started by hand. Each needs an ``OPUS_CONFIG``
naming the same database server, schema and holdings. Register the bundles first; then
start the importers; then, once every one has exited, run ``opus_import_all --finish``.

Each importer claims the largest ``pending`` bundle no other importer holds, marks it
``importing`` under its own ``import_process`` row, deletes its rows, imports it, marks
it ``done``, and claims the next, exiting when none is ``pending``. Taking the largest
first starts the large bundles at once and leaves the small ones to fill in at the end.
An importer never erases or finalizes. A bundle whose import raises or logs an error is
marked ``failed`` and its rows are deleted; the importer goes on to the next and does
not claim it again, and exits with failure at the end. Positional bundle descriptors
limit the bundles an importer claims, which is how a computer holding only some of the
holdings joins, and ``--exclude-bundles`` keeps it off every bundle its descriptors
name, which are resolved as the positional ones are, bundlesets and shorthands included
(`Selecting bundles`_); an importer whose exclusion names no bundle or bundleset exits
with failure before it claims anything. An importer that finds nothing to claim waits
for any registration in progress and looks once more before it exits, and one started
on a schema with no bundle registry waits the same way, then exits with failure if
there is still none. An importer's first interrupt makes
it finish its bundle and claim nothing new; a second makes it return its bundle to the
queue and exit, and any later one is ignored until it has.

A bundle is held by one process at a time. A plain ``opus_import --import`` and
``--delete-bundles`` refuse a bundle another process holds ``importing``, naming the
``opus_import --requeue`` that returns it once that process has stopped, and
``--register-bundles`` leaves every registered bundle's state as it is. A bundle
requeued while its first importer still ran is left to whichever importer took it next:
the first logs an error, and neither marks nor deletes it.

Almost nothing the importers write depends on which one imports a bundle or when:

* A bundle's observation ids come from its registered range.
* A mult value new to its field takes the next id of the field's counter,
  ``mult_field.last_id``, in a short transaction of its own, and is written at once.
  When another importer wrote the same value first, the stored row's id is used and the
  id taken is left unused. So with several importers a field's new values may number
  differently from one run to the next, and its ids may have gaps; with one, they number
  as the serial import does. The value's stored row is the first importer's: of two
  spellings the server's collation calls one value, and of two labels or group pins
  computed for it, the stored one is the one met first, as the conflict warning
  reports.
* Every import connection reads at ``READ COMMITTED``, and a claim, a mult id, a mult
  value's insert with its group's, and each statement of a bundle's delete are run again,
  up to five attempts with growing pauses, when the server reports a deadlock or a lock
  wait timeout.

How an importer is known to be alive
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

No timeout decides it. Each importer records itself as a row of ``import_process`` and
holds a named lock for its whole life, on a connection opened for that alone
and never reconnected (:mod:`opus_import.import_processes`). The server frees the lock
when that connection closes, however the process ends, so any computer can ask the
server whether an importer is alive. A process that exits or is killed closes it at
once. A computer that loses power or its network cannot close it, and the server frees
the lock only when it finds the connection dead, which for an idle connection is when
the server's TCP keepalive gives up: about two hours and ten minutes on Linux's defaults,
since the lock connection's idle timeout is a year on MySQL and none on PostgreSQL,
which takes no timeout that long. Until then the importer counts as alive; ending its
lock connection on the server -- ``KILL`` on MySQL, ``pg_terminate_backend`` on
PostgreSQL -- frees the lock at once. A server
restart frees every lock, so each bundle in flight is recovered, with a loss counted. The row is committed only once the lock is held, so
no reader sees a ``running`` row whose lock is free unless its importer is gone.

An importer commits nothing once it has lost its lock or its bundle. Each chunk of rows
it loads is one transaction whose first statement advances its bundle's ``rows_done``,
matching the bundle only while the registry names the importer as importing it, and which
commits only after the lock connection confirms it still holds the lock. A claim and the
move to ``done`` are checked the same way. When either check fails, the importer rolls
the chunk back, deletes its bundle's rows and returns it to ``pending``, and exits with
failure naming its lock. That delete, the delete before each import, and a recovery's
delete all run while a second connection holds the bundle's registry row, and each
first checks that the row still names the importer; so a recovery and an importer never
both act on one bundle, and no delete reaches a bundle another importer has taken since.

A plain ``opus_import`` takes no lock and records no row; its bundles keep
``process_id`` NULL and are never recovered.

``scripts/import/`` holds the wrappers the Ring-Moon Systems Node uses around that:

``import_all.sh``
    A full production import on one of the Ring-Moon Systems Node's own servers. With
    ``OPUS_IMPORT_HOSTS`` set, it refuses to run on a host that list does not match. The
    list is space-separated, and each entry is a regular expression matched anywhere in
    the host name, so ``prod`` also admits ``prod-backup``; ``^prod$`` admits only
    ``prod``. When ``OPUS_SERVED_CONFIG`` names a readable configuration file, it prints
    the lines of that file that begin with ``schema``, which in a file written from
    ``opus.toml.template`` is the database it serves. Otherwise it prints nothing about
    the served database, and the schema being served needs checking separately before
    confirming.
    It then asks for confirmation, and puts
    ``opus_import_all --scorched-earth --yes`` under ``nohup``. Everything it
    adds is specific to the Ring-Moon Systems Node; the import itself is the installed
    command.

``import_for_tests.sh``
    The fixed bundle list the integration suite runs against -- Cassini ISS, UVIS, VIMS
    and CIRS, Galileo, Voyager, Hubble, New Horizons, and the occultation bundle sets --
    held in the script's ``TEST_BUNDLES`` array and imported by ``opus_import_all
    --scorched-earth --yes --sets``: it registers the list in its order, which fixes
    every observation id, imports it with ``[import] importers`` queue importers sharing
    ``[import] workers``, and finishes the database. ``manage.py migrate`` follows. Its
    arguments are passed on to ``opus_import_all`` as given, so ``--workers`` and
    ``--importers`` set the division, as in ``import_for_tests.sh --workers 24
    --importers 6``; ``--sets`` would replace the list.
    **It begins by erasing every table the import creates** and asks for confirmation
    first, printing the schema so that the erase cannot be aimed at the wrong database.

``clone_database.sh``
    Copies a database.

The runbook is in :ref:`user_guide_deployment`; the short version is: import into a new
schema, read ``ERRORS.log``, compare against the database being served, point a test
installation at the new one, then switch the public installation over, flush the shared
cache and restart every worker process.

Authoring tools
---------------

:mod:`opus_import.util` holds two programs that are run by hand while authoring a schema
rather than during a run. Both do their work inside a ``main`` function behind an
``if __name__ == '__main__':`` guard, so importing either one -- which the documentation
build does -- runs nothing and reaches no network.

:mod:`opus_import.util.dump_pds_definitions`
    Takes the path of a PDS index label as its single argument and prints each field's
    description, reflowed, as the ``"definition":`` line a table schema wants::

        python -m opus_import.util.dump_pds_definitions /path/to/index.lbl

:mod:`opus_import.util.retrieve_ra_dec`
    Takes no arguments. It looks each star in its own ``STARS`` table up in SIMBAD --
    one HTTP request per star -- and prints the result in the form
    ``STAR_RA_DEC`` (:mod:`opus_import.config_targets.star_ra_dec`) is written in. **Merge
    its output into that table rather than replacing the table with it**: the table
    holds entries this program's list does not, and a wholesale replacement deletes
    them. The module's own docstring gives the snippet that compares the two key sets.

API reference
-------------

:doc:`api_opus_import`
