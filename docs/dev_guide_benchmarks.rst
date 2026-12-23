.. _dev_guide_benchmarks:

Benchmarks
==========

The benchmark harness under ``benchmarks/`` measures how long the import takes and how
much memory it uses, what the schema it builds weighs and how the server plans its
queries, and how long the web application takes to answer a fixed set of requests. It
measures one commit, or two commits side by side, on one machine, against servers it
starts itself. A performance claim about OPUS is made from what it records and from
nothing else.

It is not a test suite: nothing it measures passes or fails. Its own code is
unit-tested in ``tests/benchmarks/``, in the holdings-free suite.

What it measures, and at what scale
-----------------------------------

Three **scales**, each named by a file under ``benchmarks/scenarios/``:

``fixture`` (``import_fixture.toml``)
    The checked-in mini-holdings the import suite uses (:ref:`dev_guide_import_fixture`),
    built into a temporary tree and imported one bundle per invocation. Minutes, and
    needs no holdings.

``test`` (``import_test.toml``)
    The bundles ``scripts/import/import_for_tests.sh`` imports, in its order, read from
    the real holdings, in groups each imported by one invocation of the bundle-import
    step. The same database the integration suite's API goldens are pinned to.

``complete`` (``import_complete.toml``)
    Every bundle set, in the order ``opus_import_all`` registers them. Hours.

``tests/benchmarks/test_scenarios.py`` checks that the two holdings scales' groups
agree with the script and with :mod:`opus_import.import_all`.

The commands, each run from the root of a checkout as ``python -m benchmarks.<name>``:

``bench_server``
    Creates, starts, stops and reports on the MySQL server the harness owns.

``pg_server``
    Creates, starts, stops, cold-restarts and reports on the PostgreSQL server the
    harness owns.

``bench_import``
    Times import runs, invocation by invocation and step by step, on either server.

``bench_generation``
    Times an incremental update of a served schema, written in place into an import
    generation, and the switch that serves it, on the MySQL server.

``bench_db``
    Measures the schema an import built on the MySQL server, and the plans of the
    statements the web scenarios issue.

``bench_web``
    Times the web scenarios against a gunicorn it starts, in three cache states, on
    either server, on PostgreSQL against a schema an import built or a copy of a MySQL
    import.

``option_prototypes``
    Builds a schema option that is measured before it is implemented on a copy of a
    MySQL schema, and times the build.

``compare``
    Renders two result files as a before/after table, a thread sweep, or web sessions
    of the two brands side by side, and computes noise floors.

``brand_copy``, ``pg_dialect``, ``brand_probe``
    Copy a MySQL import into PostgreSQL, translate a capture's statements, and time them
    on both servers (:ref:`dev_guide_benchmarks_probe`).

The servers it owns
-------------------

The harness never uses a server it did not start, and needs no administrator access.
The servers, all on the local machine:

* **MySQL**, from the generic Linux tarball, run from a directory in your home with
  its own data directory, socket and option file, and no TCP listener at all; the data
  root holding the socket is readable by your account alone.
  ``benchmarks/scenarios/server.toml``
  names where each lives; ``benchmarks/scenarios/my.cnf.template`` is the option file,
  and :ref:`dev_guide_benchmarks_tuning` states the rule behind every setting in it. The
  harness and everything it runs reach the server through its socket: the harness puts
  the socket in ``MYSQL_UNIX_PORT``, which the MySQL client library reads for its
  default socket, and writes an ``OPUS_CONFIG`` whose host is ``localhost`` and whose
  account is the server's ``root``, which has no password. The client library reads the variable once, when the driver is first
  imported, so each bench command starts itself again with the variable set if it was
  not. It holds the imports ``bench_import`` times, the schemas ``bench_db``,
  ``bench_generation``, ``bench_web`` and ``option_prototypes`` work on, and the
  reloads ``brand_copy`` makes (:ref:`dev_guide_benchmarks_probe`). It runs in a systemd
  scope that holds it to the memory budget when it is started with ``--memory-scope``
  (:ref:`dev_guide_benchmarks_pg_scope`), and outside any scope otherwise. The lock file
  ``web_runs.lock`` in its data root keeps the commands that disturb the server apart
  from the ones that use it (:ref:`dev_guide_benchmarks_generation`).
* **PostgreSQL**, built from its source tarball and installed in a directory in your
  home. It holds the imports ``bench_import --brand postgresql`` times (:ref:`the
  import benchmark on PostgreSQL <dev_guide_benchmarks_import_postgresql>`) and copies
  of a MySQL import's rows (:ref:`dev_guide_benchmarks_probe`): ``bench_web --brand
  postgresql`` runs the web application on a schema of either kind (:ref:`the web
  benchmark on PostgreSQL <dev_guide_benchmarks_web_postgresql>`), and the cross-server
  probe replays a capture's MySQL statements on a copy, translated, so that the two
  servers can be timed on the same statements. ``server.toml``'s ``[postgresql]`` table
  names the installation and the data root, which holds the data directory, the socket, the
  server log and a lock file, and is readable by your account alone. Its path holds
  no comma, which a connection would read as the end of one host and the start of
  another; a configuration naming such a data root is refused.
  ``benchmarks/scenarios/postgresql.conf.template`` is the configuration, and
  :ref:`dev_guide_benchmarks_pg_tuning` states the rule behind every setting in it.
  The server has no TCP listener, and its one authentication rule admits your account
  through the socket as the database user of the same name (``peer``), the superuser
  ``initdb`` created. The harness's own connections name the socket directory, the
  port, the account, the database and the session options themselves, and are refused
  while the environment sets any other variable ``libpq`` would read for them
  (``PGSERVICE``, ``PGTZ`` and ``PGSSLMODE`` among them), which no connection parameter
  overrides: the refusal names each one, and unsetting them lets the command run.
  It always runs in a systemd scope that holds it to the memory budget
  (:ref:`dev_guide_benchmarks_pg_scope`). Every ``pg_server`` command that changes the
  server holds the lock file while it runs, so a second is refused rather than stopping
  a server the first is using, and ``stop`` stops only a server running in that scope,
  leaving one started any other way alone.
* **memcached**, on the port ``benchmarks/scenarios/web.toml`` names, with the item
  memory it names. It is started and stopped by each command that needs it.
* **gunicorn**, running the side's web application with ``gthread`` workers, the
  worker and thread counts from ``web.toml``, and as many connections per worker as
  threads, with ``benchmarks/gunicorn_hooks.py`` as its configuration file. Each worker
  loads the application when it starts, its URLconf included: Django otherwise imports
  the URLconf, and with it every view module, on a process's first request, which would
  charge a quarter of a second to whichever measured request happened to reach a worker
  first. The same file has each worker write a line to a served log when it is ready and
  after every request it serves, naming itself and the request, which is how the
  harness knows which worker served what.

.. _dev_guide_benchmarks_tuning:

The MySQL tuning baseline
~~~~~~~~~~~~~~~~~~~~~~~~~

The harness-owned server runs ``benchmarks/scenarios/my.cnf.template``, filled in by
``benchmarks/bench_server.py`` from ``benchmarks/scenarios/server.toml``. Results are
judged against each other, not against this baseline; it exists so that every result is
measured on a server configured by stated rules rather than by MySQL's defaults for a
small machine. What each setting does for OPUS, and how to set a server that imports or
serves OPUS, is :ref:`user_guide_database_server`; this baseline adds only what measuring
needs, such as the exact cold start.

The rules that MySQL's documentation gives in terms of the machine's memory are applied
to ``memory_budget_gb`` in ``server.toml`` rather than to the machine's total, because
the measuring machine runs other work too. With the budget at 24 GiB the server gets an
18 GiB buffer pool (15 GiB when it runs in its memory scope,
:ref:`below <dev_guide_benchmarks_pg_scope>`) and a 14 GiB redo log;
``tests/benchmarks/test_bench_server.py`` checks one budget in each band of the
documented tables.

.. list-table::
   :header-rows: 1

   * - Setting
     - Value
     - Rule
     - Source
   * - ``innodb_buffer_pool_size``
     - 128 MiB below 1 GiB of budget, half the budget up to 4 GiB, three quarters above (five eighths for a server in its memory scope), in whole chunks
     - ``innodb_dedicated_server``'s automatic buffer pool size, less in the memory scope to leave room for the import's key builds
     - `17.8.12 Enabling Automatic InnoDB Configuration for a Dedicated MySQL Server <https://dev.mysql.com/doc/refman/8.0/en/innodb-dedicated-server.html>`__, Table 17.8
   * - ``innodb_buffer_pool_chunk_size``
     - 128 MiB
     - The default; the pool must be a multiple of the chunk size times the instances
     - `17.8.3.1 Configuring InnoDB Buffer Pool Size <https://dev.mysql.com/doc/refman/8.0/en/innodb-buffer-pool-resize.html>`__
   * - ``innodb_buffer_pool_instances``
     - 1
     - One pool, so the cold-start state is one thing
     - `17.8.3.1 Configuring InnoDB Buffer Pool Size <https://dev.mysql.com/doc/refman/8.0/en/innodb-buffer-pool-resize.html>`__
   * - ``innodb_redo_log_capacity``
     - 100 MiB below 2 GiB of budget; ``round(0.5 × GB) × 0.5`` GiB up to 4; ``round(0.75 × GB) × 0.5`` GiB up to 10.66; ``round(0.5625 × GB)`` GiB up to 170.66; 128 GiB above
     - ``innodb_dedicated_server``'s automatic redo log capacity (8.0.30 and later)
     - `17.8.12 Enabling Automatic InnoDB Configuration for a Dedicated MySQL Server <https://dev.mysql.com/doc/refman/8.0/en/innodb-dedicated-server.html>`__, Table 17.9
   * - ``innodb_flush_method``
     - ``O_DIRECT``
     - No reads through the operating system's page cache, so a restart is a cold start
     - `InnoDB Startup Options and System Variables <https://dev.mysql.com/doc/refman/8.0/en/innodb-parameters.html#sysvar_innodb_flush_method>`__
   * - ``innodb_io_capacity``
     - 1000
     - The documentation's figure for a higher-end, bus-attached SSD
     - `17.8.7 Configuring InnoDB I/O Capacity <https://dev.mysql.com/doc/refman/8.0/en/innodb-configuring-io-capacity.html>`__
   * - ``innodb_io_capacity_max``
     - 2000
     - Twice ``innodb_io_capacity``, the documentation's starting point
     - `17.8.7 Configuring InnoDB I/O Capacity <https://dev.mysql.com/doc/refman/8.0/en/innodb-configuring-io-capacity.html>`__
   * - ``sort_buffer_size``
     - 256 KiB
     - The default
     - `Server System Variables <https://dev.mysql.com/doc/refman/8.0/en/server-system-variables.html#sysvar_sort_buffer_size>`__
   * - ``tmp_table_size``
     - 16 MiB
     - The default
     - `Server System Variables <https://dev.mysql.com/doc/refman/8.0/en/server-system-variables.html#sysvar_tmp_table_size>`__
   * - ``temptable_max_ram``
     - 1 GiB
     - The default
     - `Server System Variables <https://dev.mysql.com/doc/refman/8.0/en/server-system-variables.html#sysvar_temptable_max_ram>`__
   * - ``local_infile``
     - ``ON``
     - A bulk loader may use ``LOAD DATA LOCAL INFILE``
     - `Server System Variables <https://dev.mysql.com/doc/refman/8.0/en/server-system-variables.html#sysvar_local_infile>`__
   * - ``skip-networking``
     - set
     - No TCP listener: the harness and everything it runs connect through the socket
     - `Server System Variables <https://dev.mysql.com/doc/refman/8.0/en/server-system-variables.html#sysvar_skip_networking>`__
   * - ``mysqlx``
     - ``OFF``
     - No X Protocol listener either
     - `X Plugin Options and Variables <https://dev.mysql.com/doc/refman/8.0/en/x-plugin-options-system-variables.html#option_mysqld_mysqlx>`__
   * - ``skip-log-bin``
     - set
     - No binary log; ``log_bin = OFF`` would instead name a log file ``OFF``
     - `Binary Logging Options and Variables <https://dev.mysql.com/doc/refman/8.0/en/replication-options-binary-log.html>`__
   * - ``max_digest_length``
     - 4096
     - Long enough that wide search statements keep distinct digests
     - `Server System Variables <https://dev.mysql.com/doc/refman/8.0/en/server-system-variables.html#sysvar_max_digest_length>`__
   * - ``performance_schema_max_digest_length``
     - 4096
     - The same for the Performance Schema; capped by ``max_digest_length``
     - `Performance Schema System Variables <https://dev.mysql.com/doc/refman/8.0/en/performance-schema-system-variables.html#sysvar_performance_schema_max_digest_length>`__
   * - ``innodb_buffer_pool_load_at_startup``, ``innodb_buffer_pool_dump_at_shutdown``
     - ``OFF``
     - No buffer pool carried across a restart
     - `17.8.3.6 Saving and Restoring the Buffer Pool State <https://dev.mysql.com/doc/refman/8.0/en/innodb-preload-buffer-pool.html>`__

The template also names the server's paths (``basedir``, ``datadir``, ``socket``,
``pid-file`` and ``log-error``), which ``bench_server.py`` fills in. Every other setting
is the server's default, and every result records the values the running server reports
for the settings above and a few more (``RECORDED_SETTINGS`` in ``bench_server.py``).

.. _dev_guide_benchmarks_pg_tuning:

The PostgreSQL tuning baseline
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The harness-owned PostgreSQL server runs ``benchmarks/scenarios/postgresql.conf.template``,
filled in by ``benchmarks/pg_server.py`` and written over the data directory's
``postgresql.conf`` at every start. It is sized from the same budget as the MySQL
server, read from the one place that states it, ``[mysql]``'s ``memory_budget_gb``;
``--memory-budget-gb`` replaces it for one ``pg_server`` command. In both baselines a
setting that departs from the server's default is a rule the server's documentation
states, applied to the budget; this one keeps one exception apart in its own group: a
setting matched to the MySQL baseline for parity. A setting the documentation gives no
rule for, and that parity does not name, is left at its default. The template quotes
each rule and its page beside the setting. With the budget at 24 GiB the server gets
6 GiB of shared buffers, plans with a 24 GiB effective cache, and lets its WAL grow to
14 GiB between checkpoints. What OPUS needs of a PostgreSQL server is
:ref:`user_guide_installation_postgresql`.

Three things about durability are matched to the MySQL baseline, and no more. A commit
is flushed to disk before it returns: MySQL keeps ``innodb_flush_log_at_trx_commit`` at
its default of 1, and PostgreSQL keeps ``fsync`` and ``synchronous_commit`` on. A page
torn by a crash can be repaired: MySQL keeps its doublewrite buffer, and PostgreSQL
keeps ``full_page_writes`` on, logging a page whole at its first change after a
checkpoint. Neither keeps a log for anything but crash recovery: MySQL writes no binary
log, and PostgreSQL's ``wal_level`` is ``minimal``, with no archive. What each server
writes to its log is not matched, since ``wal_level = minimal`` lets a PostgreSQL
transaction that creates a table skip the WAL for its rows; :ref:`the copy loads
<dev_guide_benchmarks_load_logging>` say what each load writes.

.. list-table::
   :header-rows: 1

   * - Setting
     - Value
     - Rule
     - Source
   * - ``shared_buffers``
     - A quarter of the budget from 1 GiB of budget up, in whole 8 KiB blocks; the default (128 MiB) below
     - "a reasonable starting value for shared_buffers is 25% of the memory in your system" on a dedicated server with 1 GB or more; the documentation names no figure below that
     - `19.4. Resource Consumption <https://www.postgresql.org/docs/19/runtime-config-resource.html#GUC-SHARED-BUFFERS>`__
   * - ``effective_cache_size``
     - The budget
     - The planner's estimate of the cache a query has, which counts "both PostgreSQL's shared buffers and the portion of the kernel's disk cache that will be used for PostgreSQL data files"; the memory scope holds the two to the budget together
     - `19.7. Query Planning <https://www.postgresql.org/docs/19/runtime-config-query.html#GUC-EFFECTIVE-CACHE-SIZE>`__
   * - ``wal_level``
     - ``minimal``
     - No WAL beyond "the information required to recover from a crash or immediate shutdown", as the MySQL server keeps no binary log
     - `19.5. Write Ahead Log <https://www.postgresql.org/docs/19/runtime-config-wal.html#GUC-WAL-LEVEL>`__
   * - ``max_wal_senders``
     - 0
     - The server does not start with ``wal_level = minimal`` and any WAL sender; the default is 10
     - `19.6. Replication <https://www.postgresql.org/docs/19/runtime-config-replication.html#GUC-MAX-WAL-SENDERS>`__
   * - ``fsync``, ``synchronous_commit``, ``full_page_writes``
     - ``on``
     - The defaults, stated: a commit is flushed before it returns, and a page's first change after a checkpoint is logged whole
     - `19.5. Write Ahead Log <https://www.postgresql.org/docs/19/runtime-config-wal.html#GUC-FSYNC>`__
   * - ``listen_addresses``
     - empty
     - No TCP listener: the harness and everything it runs connect through the socket
     - `19.3. Connections and Authentication <https://www.postgresql.org/docs/19/runtime-config-connection.html#GUC-LISTEN-ADDRESSES>`__
   * - ``unix_socket_directories``, ``unix_socket_permissions``
     - The data root; ``0700``
     - The socket in a directory only your account can enter, open to the owner alone
     - `19.3. Connections and Authentication <https://www.postgresql.org/docs/19/runtime-config-connection.html#GUC-UNIX-SOCKET-DIRECTORIES>`__

One setting is not a documentation rule but parity with the MySQL baseline. The two
servers' crash-recovery logs are given the same size, so that neither checkpoints more
often than the other merely because of a default. PostgreSQL's documentation gives no
sizing figure for it.

.. list-table::
   :header-rows: 1

   * - Setting
     - Value
     - Parity with
     - Source
   * - ``max_wal_size``
     - The MySQL baseline's ``innodb_redo_log_capacity`` for the same budget (``redo_log_capacity`` in ``bench_server.py``); the default is 1 GiB
     - ``innodb_redo_log_capacity``, sized by ``innodb_dedicated_server``'s rule
     - `19.5. Write Ahead Log <https://www.postgresql.org/docs/19/runtime-config-wal.html#GUC-MAX-WAL-SIZE>`__

``initdb`` creates the cluster with the ``UTF8`` encoding and the C locale from the C
library, and with data checksums, which ``pg_server init`` asks for (``initdb``'s
default only from PostgreSQL 18) because InnoDB's page checksums are on by default. A
copy that needs an ICU collation creates it in its own schema.

These defaults are left as they are because the documentation gives no rule for them
and parity names none, and each bears on a comparison with MySQL:

.. list-table::
   :header-rows: 1

   * - Setting
     - Default
     - What it means for a comparison
   * - ``random_page_cost``
     - 4.0
     - The documentation states no figure for solid-state storage
   * - ``work_mem``, ``maintenance_work_mem``
     - 4 MiB, 64 MiB
     - Sorts, hashes and index builds spill to disk beyond them
   * - ``max_parallel_workers_per_gather``, ``max_parallel_maintenance_workers``, ``max_parallel_workers``
     - 2, 2, 8
     - A query or an index build may use worker processes beside its own
   * - ``io_method``, ``io_min_workers``, ``io_max_workers``
     - ``worker``, 2, 8
     - Reads are issued ahead by I/O worker processes
   * - ``effective_io_concurrency``, ``maintenance_io_concurrency``
     - 16, 16
     - How many reads a session issues ahead
   * - ``jit``
     - ``off``
     - No query is compiled; the installation is built without LLVM in any case
   * - ``autovacuum``
     - ``on``
     - The launcher may vacuum or analyze a table while statements are timed
   * - ``huge_pages``
     - ``try``
     - Ordinary pages wherever the machine reserves no huge pages

``server_environment`` in ``pg_server.py`` reads the values the running server reports
for the settings of these tables and a few more (``RECORDED_SETTINGS``), with the
``memory.max`` of the scope the server runs in.

.. _dev_guide_benchmarks_pg_scope:

The memory scope and the cold start
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The MySQL server reads its files with ``O_DIRECT``, so its buffer pool is all the cache
it has. PostgreSQL reads through the operating system's page cache as well as its
shared buffers, so a budget given to shared buffers alone would let it cache the rest of
the machine. ``python -m benchmarks.pg_server start`` therefore starts the postmaster
with ``systemd-run --user --scope``, in a scope named ``opus-bench-postgresql`` whose
``MemoryMax`` is the budget and whose ``MemorySwapMax`` is zero. Every process the
postmaster starts runs in the scope, and the page cache a process reads into is charged
to its cgroup, so shared buffers, the backends' own memory and the cache of the data
files are held to the budget together; at the limit the kernel reclaims the scope's
cache. The user's own systemd instance makes the scope, so no administrator access is
involved, but its memory controller has to be available to that instance.

``python -m benchmarks.bench_server start --memory-scope`` starts mysqld the same way,
in a scope named ``opus-bench-mysql`` held to the same budget, so that a comparison of
the two servers holds both to one limit, each process and cache included. MySQL started
without the option runs outside any scope, as a MySQL command given no
``--memory-scope`` expects it to.
Both commands share the mechanism, ``benchmarks/memory_scope.py``; each waits, before it
starts its server, for systemd to collect a scope of the same name that a stopped server
left, since the name is refused until then.

A MySQL server started in its scope gets a smaller buffer pool than one started without
it: above a 4 GiB budget, five eighths of the budget rather than
``innodb_dedicated_server``'s three quarters, rounded down to whole chunks; the smaller
budgets keep the rule of the table above. The scope's ``MemoryMax`` is the budget all the
same, as PostgreSQL's is. Inside the limit the server holds its pool, the sort buffers of the
import's key builds -- together at most a quarter of the pool, each at most
4,294,967,295 bytes, as the import sizes them (:ref:`dev_guide_import_steps_create_indexes`) -- and
its other memory. A complete-scale import's server, measured without a limit, peaked at
24.33 GiB resident with an 18 GiB pool and one 4 GiB sort, about 2.3 GiB besides them,
so three quarters of a 24 GiB budget leave no room for the key builds; five eighths give
a 15 GiB pool and at most 3.75 GiB of sort, and leave about 3 GiB. A server started
without the scope has three quarters. A command that records the server's settings and
then restarts it refuses a running MySQL server whose pool is not the one its restarts
give it -- one started in the scope for a command that restarts it without, or the other
way round -- since the result's environment records the running server's settings before
the first restart. These are ``bench_import``; ``bench_web``, unless ``--app-cold-only``
leaves the server unrestarted; ``bench_db --option-probe``; ``option_prototypes``; and a
MySQL ``brand_probe`` session.

Once the server answers, ``start`` reads the server's cgroup from
``/proc/<pid>/cgroup``, and that cgroup's ``memory.max`` and ``memory.swap.max``. If the
server is not in its scope, ``memory.max`` is not the budget, or swap is allowed, it
shuts the server down and fails: the server never runs without the limit it was started
to have. ``python -m benchmarks.pg_server status`` and
``python -m benchmarks.bench_server status`` print the server's cgroup and, when it is
the harness's scope, its limits, its ``memory.current`` and its ``memory.peak``, page
cache included. ``memory.peak`` is the most the scope has held since it was made, so it
starts again with each start of the server.

A clean restart is a cold start for MySQL: the server reads its files past the page
cache and neither dumps nor loads its buffer pool (:ref:`dev_guide_benchmarks_tuning`).
A restart alone is not a cold start for PostgreSQL, since its files stay in the page
cache; pages already cached are also charged to whichever cgroup first read them, not to
the scope. ``python -m benchmarks.pg_server cold-restart`` stops the server, syncs every
regular file of the data directory and advises ``POSIX_FADV_DONTNEED`` over it, which
needs no privilege, and starts the server again. ``benchmarks/page_cache.py`` does the
eviction, and counts each file's cached pages with ``mincore`` over a mapping of the
file, which reads nothing into the cache. The command prints the data directory's cached
pages once the server has stopped and once the eviction is done, so a run can record
that its cold start was cold.

.. _dev_guide_benchmarks_setup:

Setting up a machine
--------------------

Install the harness's own dependencies beside the development ones::

    pip install -e ".[dev,benchmarks]"

The ``benchmarks`` extra is gunicorn, ``psutil``, ``psycopg`` (with its binary extra,
which carries its own ``libpq``, so no PostgreSQL client library has to be installed)
and ``pymemcache``. Without
``pymemcache`` the web application falls back to its local-memory cache, and
``bench_web`` refuses to run.

memcached has to be installed; ``server.toml`` names the binary. MySQL comes from the
generic Linux tarball for glibc 2.28, unpacked into its own directory under your home,
which is where ``server.toml``'s ``basedir`` points. On a distribution that ships the
tarball's ``libaio.so.1`` under another name -- Ubuntu 24.04's ``libaio1t64`` installs
``libaio.so.1t64`` -- make a private library directory with a link under the old name,
and point ``library_dir`` at it; no root access is involved::

    mkdir -p ~/opt/mysql/lib
    ln -s /lib/x86_64-linux-gnu/libaio.so.1t64 ~/opt/mysql/lib/libaio.so.1

Then create the data directory once, and start the server::

    python -m benchmarks.bench_server init
    python -m benchmarks.bench_server start

Every bench command that runs on MySQL starts the server itself if it is down, and
stops it again when it finishes; ``bench_generation`` and ``bench_web
--app-cold-only`` never start, stop or restart it, and refuse to run while it is down.
Started by hand, it stays up until ``python -m benchmarks.bench_server stop``.

PostgreSQL is built from its source tarball from postgresql.org, checked against the
SHA-256 published beside it, and installed under your home at the prefix
``server.toml``'s ``[postgresql]`` ``basedir`` names. The build needs a C compiler, GNU
make, Perl, Flex and Bison -- which the build requires, and which build from their own
source tarballs into a private prefix put first on ``PATH`` for the build where the
distribution's are not installed -- and the headers of zlib, OpenSSL, zstd and ICU.
The schema a PostgreSQL import writes (:ref:`dev_guide_import_db_pg_layout`), and a copy
in :ref:`the application layout <dev_guide_benchmarks_application_layout>`, give text
an ICU collation, which a server built without ICU cannot create. Readline and LZ4 are
left out, so no headers beyond those are needed. From a build directory beside the unpacked
source, build and install the server with its contrib modules::

    ../postgresql-<version>/configure --prefix=$HOME/opt/postgresql/postgresql-<version> \
        --with-ssl=openssl --with-zstd --with-icu --without-readline --without-lz4
    make world-bin
    make install-world-bin

Then create its data directory once, and start it::

    python -m benchmarks.pg_server init
    python -m benchmarks.pg_server start

``bench_import`` and ``bench_web`` given ``--brand postgresql`` start the server
themselves if it is down, and stop it again when they finish; started by hand, it stays
up until ``python -m benchmarks.pg_server stop``.

Both servers take the same budget, ``server.toml``'s ``memory_budget_gb``, so with both
up the machine holds two budgets. Keep it within what the machine can spare;
``--memory-budget-gb`` gives one ``pg_server`` or ``bench_server`` command a smaller one
where there is not room for two. Before a complete-scale import, check that the
filesystem of the data directory of the server it imports into has room for the whole
schema. Never time a step on both servers at once.

A second PostgreSQL installation, such as another major version, runs beside the first
from a file of ``server.toml``'s form whose ``[postgresql]`` table names that
installation, a data root of its own, and in ``scope_unit`` a scope of its own (the
scope is ``opus-bench-postgresql`` where the table names none). Its ``[mysql]``
``memory_budget_gb`` is the budget that server is sized and held to, so a file meant for
timing gives the same figure as ``server.toml``. ``[postgresql]``'s optional
``library_dir`` is put first on ``LD_LIBRARY_PATH`` for ``initdb`` and for every start of
the server, cold restarts included, as ``[mysql]``'s is for mysqld: an installation
unpacked from a distribution's packages rather than installed may need it for a library
its packages depend on, such as the one its JIT provider loads. ``pg_server``,
``brand_copy``, ``bench_import``, ``bench_web`` and ``pg_compare`` read the file in place
of ``server.toml`` when given ``--server-file``::

    python -m benchmarks.pg_server --server-file <file> init
    python -m benchmarks.pg_server --server-file <file> start
    python -m benchmarks.brand_copy --server-file <file> load-postgresql ...
    python -m benchmarks.bench_web --brand postgresql --server-file <file> ...

They read only the PostgreSQL server from that file; the MySQL server, memcached and the
results directory come from ``server.toml``. For ``bench_web --brand postgresql``
every step on PostgreSQL goes to that server: the check of the schema served, the
connection limit, a copy's saved rows, the cold restarts, the memory scope and the
configuration the application is started with. Whichever installation a server is of, a PostgreSQL run refuses to start
while any PostgreSQL server of the account other than its own is running, and a MySQL
run with ``--memory-scope`` while any is, naming each one's data directory and the
``pg_ctl`` command that stops it. A result file records the server's
``server_version`` and its settings, ``jit`` among them, and holds one server's runs, since the version is pinned. Sessions of
two PostgreSQL versions share the ``postgresql`` brand in their names and are told apart
by their session labels and by that version: ``compare --brands`` sets two servers side
by side, each named by its brand and version, and a PostgreSQL web session also by the
kind of schema it served, so it takes MySQL against one PostgreSQL version, one
PostgreSQL version against another, or one PostgreSQL server serving a schema an import
built against the same server serving a copy (the first file's is then the baseline),
and refuses a third. Two PostgreSQL servers' copies must be loads of one dump, in one
layout and schema.

The holdings scales read the holdings roots from ``import_test.toml`` and
``import_complete.toml``, which name them through the ``PDS_DROPBOX_ROOT`` environment
variable: set it to the directory holding ``holdings/`` and ``pds4-holdings/``.

Running one side
----------------

Each command measures one **side** -- the code installed in one virtual environment
from one checkout -- named by ``--python`` (the environment's interpreter) and
``--repo-root`` (the checkout). The harness itself always runs from the checkout being
changed, and asks each side's own ``opus_import --help`` how that side spells each step
of the sequence, so it measures older commits as well as its own. Every command refuses
to run with ``PYTHONPATH`` set, since everything it starts would import from there
rather than from the side's checkout. For the same reason, before it runs anything,
every command asks the side's interpreter where it finds ``opus_app`` and
``opus_import``, and refuses, naming both directories, unless each is under the
checkout's ``src``: an environment with another checkout installed would run that
checkout's code under this one's commit. Each side's environment therefore has its own
checkout installed editable, as ``pip install -e`` does.

Every command takes the same label options, which name the result file it writes:
``--scale``, ``--side`` (``before`` for the base, ``after`` for the change),
``--session`` (letters and digits, so that two sessions on one day differ), and
``--pr`` (the change's tag, which begins ``PR`` and a dash). A floor session on one
side, at fixture scale::

    python -m benchmarks.bench_import --scale fixture --side before --pr <tag> \
        --session a --python venv/bin/python --repo-root .
    python -m benchmarks.bench_db --scale fixture --side before --pr <tag> \
        --session a --python venv/bin/python --repo-root . --dump-queries
    python -m benchmarks.bench_web --scale fixture --side before --pr <tag> \
        --session a --python venv/bin/python --repo-root .

``bench_import`` makes the scenario's ``runs`` unless ``--runs`` says otherwise, and
``bench_web`` makes ``web.toml``'s count for the scale. ``bench_db`` and ``bench_web``
use the schema the side's newest import built, which the result file records;
``--schema`` names another.

What an import run is
~~~~~~~~~~~~~~~~~~~~~

One run is the whole sequence a database is built with -- the erase, one bundle-import
invocation per group, the finalization, the dictionary, Django's migration and the
validation -- into a schema of its own. The newest run's schema is kept; the older
ones are dropped. At fixture scale the sequence is
``import_tests.tools.build_run.perform_run``'s; at the holdings scales it is the
scenario file's groups. At test scale the run goes on to import the scenario's largest
bundle alone into a fresh schema, and to time the **incremental group**: a copy of the
finished schema, the largest bundle imported into it, and the finalization sequence. On
MySQL the copy is ``benchmarks/schema_copy.py``'s ``clone_schema``; on PostgreSQL it is
``import_tests.tools.schema_copy.clone_schema``'s, which rebuilds the schema from the
catalog.

Every timed import starts on a **freshly restarted server**: before each run, before the
largest bundle's import alone, and between the incremental group's copy and its append.
On MySQL the harness shuts the owned server down cleanly, which writes out every dirty
page and checkpoints the redo log, and starts it again. On PostgreSQL it restarts the
owned server cold (:ref:`dev_guide_benchmarks_pg_scope`): stopped, its data directory
evicted from the page cache, and started again; a start that leaves more of the data
directory cached than ``scenarios/brand_probe.toml``'s ``[cold_start.postgresql]`` limit
allows fails the run. Without a fresh server, each run would inherit the dirty pages and
the log the runs before it left, and a session's later runs would be slower than its
first by their position alone. The run's details record each restart and how long it
took (``server_restarts``), and on PostgreSQL each start's figures (``cold_starts``).

At fixture and test scale the timed runs are preceded by one **warm-up import** of the
scale's bundles, without finalization, recorded in the result file as a run of kind
``import_warmup`` and never compared. Every run starts on a cold server -- MySQL reads its
own files with ``O_DIRECT``, so its buffer pool is all its cache, and PostgreSQL's cold
restart evicts its data directory from the page cache -- but the import reads the holdings
through the operating system's page cache: without the warm-up, a session's first run
would read them from disk and its later runs from memory, by an amount that depends on
what the computer did before the session. The complete scale's holdings do not fit in the
page cache, so each of its runs reads them from disk alike, and it has no warm-up.

Each invocation's wall-clock and memory are recorded -- each process's peak resident set
and the peak, over once-a-second samples, of the process tree's summed proportional set
size, the owned server and every process it started left out, so that a PostgreSQL
server's backends are not counted as the import's -- with the step timings the
invocation writes through ``--timing-json`` (:ref:`dev_guide_import_running`), and the
server's counters over the run.

On MySQL some of those counters show whether a run reached the server's **sustained write
limit**: the bytes written to data files and to the redo log, the pages flushed, and the
waits for a free buffer-pool page (``Innodb_data_written``, ``Innodb_os_log_written``,
``Innodb_buffer_pool_pages_flushed`` and ``Innodb_buffer_pool_wait_free``, each as
``import.server.<counter>``). Beside them, ``import.server.peak_checkpoint_age_bytes`` is
the largest checkpoint age the server reached -- ``Innodb_redo_log_current_lsn`` less
``Innodb_redo_log_checkpoint_lsn``, sampled on the memory samples' beat -- which nears
``innodb_redo_log_capacity`` when the server is holding writes back to flush; a server
older than 8.0.30 reports neither number, and the metric is left out. On PostgreSQL the
run records one counter in their place, ``import.server.wal_bytes``: how far the server's
write-ahead log advanced over the run, which is every byte of log written meanwhile, the
counterpart of ``Innodb_os_log_written``. The checkpoint age has no PostgreSQL
counterpart, and the environment's ``not_recorded`` names what is left out, with the
reason.

Every invocation's import log names the **bulk-load path** it took
(:ref:`dev_guide_import_db_bulk_load`). A run's details list the paths its logs name
(``bulk_load_paths``), and the result's environment records as ``bulk_load_path`` every
path any of the file's runs took, warm-up included, each once. A run whose import names
none counts as ``insert_rows packets``, the path of a side whose import has no bulk load,
so a session whose runs took different paths shows both.
``--profile`` runs the holdings scales' bundle imports under :mod:`cProfile` and keeps
the twenty functions with the highest cumulative time; a profiled run is recorded
apart from the timed ones and never compared. ``--reuse-schema NAME`` imports nothing
and records ``NAME`` as the side's schema, or with ``--clone`` a timed copy of it.
``--import-key KEY=VALUE``, repeatable, adds an ``[import]`` key to every configuration
the run writes -- ``index_workers=22``, say, to time finalization's key builds over more
connections than the default -- and the result's environment records the keys as
``import_keys``. A value is written as TOML would read it: ``true`` and ``false`` as
booleans, a whole or finite decimal number as a number, and anything else as a string.
``log_file`` and ``debug_log_file`` are refused, since the harness
reads each run's logs from where it put them. A result file holds runs of one set of
keys: a run with others is refused, as a run of another commit is, and a file whose
runs record no keys takes only runs that set none. In the same way a file holds runs of
one ``--importers`` count, one ``--coordinator`` count, or neither, and a file whose runs
record no count takes only runs in one process. A MySQL file holds runs of one buffer pool
size (``innodb_buffer_pool_size`` in ``server_settings``), whichever command recorded
them, so runs on a server started in its memory scope and on one started without it never
share a file. A side whose configuration does not
know a key refuses the file, so it is given only to a side that does.

``--workers-sweep N,N,...`` chooses an ``[import] workers`` count rather than measuring a
change. Instead of the timed runs, it imports the scenario's largest bundle alone,
without finalization, into a fresh schema on a freshly restarted server, once per count:
each count is capped at the ceiling the import itself would apply -- the counted cores
times ``cpu_fraction``, from ``--import-key`` where given and the default otherwise
(:ref:`dev_guide_import_running_parallelism`) -- and each distinct
capped count runs once, in the order first asked for. Each is recorded as a run of kind
``import_sweep`` holding the import's wall-clock, its ``obs_general`` rows per second and
the process tree's peak proportional set size, with the count in its details; a warm-up
import comes first at a scale whose timed runs have one. ``compare`` never compares a
sweep run, so give the sweep a session of its own. It takes none of ``--reuse-schema``,
``--stop-before-finalization`` and ``--profile``, and a scale whose scenario names no
largest bundle refuses it::

    python -m benchmarks.bench_import --scale test --side after --pr <tag> \
        --session sweep --python venv/bin/python --repo-root . --workers-sweep 1,2,4,8,16

``--importers N`` times an import by several queue importers instead of one process,
for a side whose ``opus_import`` has ``--join``. Each run is the side's erase, one
``opus_import --register-bundles`` of every group of the scenario in import order,
``N`` ``opus_import --join`` processes started together, and the finalization sequence.
Neither this nor ``--coordinator M`` imports the largest bundle alone or times the
incremental group, so a multi-importer run has neither measurement.
Each importer has a configuration and a log directory of its own and an equal share of
the ``workers`` total ``--import-key workers=W`` gives, or of 1 when none is given; a
total that ``N`` does not divide is refused, so the importers together use exactly the
workers a one-process run of the same total uses. Every other ``--import-key``, such as
``transaction_rows=1000``, reaches every importer. The importers' phase is recorded as
one invocation, ``join``, timed from the first importer's start to the last one's exit,
with the memory of every importer's process tree; ``import.bundle_imports.wall_s``
counts it, so the run's ``import.wall_s`` lines up with a one-process run's. The run
also records ``import.registration.wall_s`` and, in its details, the importer count,
each importer's workers, and each bundle's ``size_estimate``, its ``import_bundle`` time
from the importers' timings and its ``rows_done``. A side without ``--join`` refuses
the option and is measured as one process with the same ``--import-key workers=W``. A
scenario group that carries options of its own refuses it too, since one registration
cannot give a group options. The runs are of kind ``import`` and compare like any
other::

    python -m benchmarks.bench_import --scale test --side after --pr <tag> \
        --session a --python venv/bin/python --repo-root . \
        --importers 4 --import-key workers=8

Both kinds of run with several importers record each importer's **idle time**, from the
end of its last bundle to the exit of the run's last importer, read from the importers'
own information logs (``benchmarks/importer_logs.py``): each bundle's ``Importing``
block, and the record each importer writes as it exits. An importer that imported no
bundle was idle from its start. The run records ``import.importer_idle_s.max`` and
``import.importer_idle_s.sum``, and the per-importer list, with each importer's log and
bundles, in its details under ``importer_idle_s``.

``--coordinator M`` times the import under ``opus_import_all`` instead, for a side whose
``opus_import_all`` has ``--importers`` and ``--sets``. Each run is the side's erase,
then one ``opus_import_all --sets <groups> --importers M --workers W`` in its default
mode, which registers the scenario's groups in import order, divides the ``workers``
total ``--import-key workers=W`` gives (or 1) among the ``M`` importers it starts and
tracks, and runs its closing sequence once every bundle is done, then Django's
migration. The coordinator divides an uneven total itself, the first importers taking
one more, so any total from ``M`` up to the worker ceiling
(:ref:`dev_guide_import_running_parallelism`) is accepted; a total ``--importers`` must also
take, one every count of a comparison divides, keeps the two kinds of run alike. The
coordinator's closing sequence is ``--finalize``, ``--import-dictionary``,
``--validate`` and ``--write-schema-version``, the finalization sequence less Django's
migration, so the run adds the migration as its own invocation: the work is the same as
an ``--importers`` run's, with the migration last instead of before the validation.
``opus_import_all`` is recorded as one invocation, ``coordinator``, which
``import.wall_s`` counts with the erase and the migration. Its phases come from its own
standard output, read as it is printed
(``coordinator_phases`` in ``benchmarks/importer_logs.py``): the registration, from the
registration's command to the first importer's start, is
``import.registration.wall_s``; the importers' phase, from there to the first closing
command, is ``import.bundle_imports.wall_s``; and each closing invocation, to the next
command or the coordinator's exit, is ``import.invocation.<role>.wall_s``, which with the
migration make ``import.finalization.wall_s``. Between its passes over the registry the
coordinator stops waiting within a fraction of a second of an importer of its own
exiting, then makes a pass, recovering and reporting, before it can return; its
importers' phase, and its ``import.wall_s``, carry that time past the last importer's
exit, which a run with ``--importers`` does not. The idle times stop at the last exit
either way. The
coordinator's importers cannot be
given a timing file each, so each bundle's ``import_bundle`` time is its ``Importing``
block's elapsed time in its importer's log, which covers the same call the timing
covers. The details hold the importer count, each importer's workers as the
coordinator's first line states them, the three phases, and each bundle as an
``--importers`` run records it. A side without such an ``opus_import_all`` refuses the
option, and ``--coordinator`` takes no other mode. ``opus_import_all`` runs in a process
group of its own: a Ctrl-C reaches the harness alone, which passes each one on to it and
waits for it to exit, so the server is stopped only once its importers have drained or
aborted. For four importers sharing 20 workers::

    python -m benchmarks.bench_import --scale test --side after --pr <tag> \
        --session a --python venv/bin/python --repo-root . \
        --coordinator 4 --import-key workers=20

``--register-only`` times the registration alone: it registers every group of the
scenario into a scratch schema, which it drops afterwards, and records a run of kind
``register`` holding ``import.registration.wall_s``. Registration reads each bundle's
primary index labels, so at the complete scale this is the cost of preparing a full
import before any importer starts. It takes no other mode, and a side without
``--register-bundles`` refuses it.

**A run that fails records nothing.** It fails when an invocation exits non-zero; when
a bundle-import invocation leaves any bundle it imports without a row in
``obs_general`` (the bundles are its descriptors expanded by the side's own code, less
the ones the import deliberately skips); when the importers of an ``--importers`` or ``--coordinator`` run
leave a registered bundle that is not ``done``; when a coordinator's output does not
mark its phases; or when the run's ``ERRORS.log`` is not empty,
because several steps log an error and still exit zero. Each run starts with a log
directory of its own, and an ``ERRORS.log`` already holding anything fails it before it
starts.

A schema whose ``obs_general`` is a view of the rows in the import generation it serves
holds its observations in the base table ``obs_general_rows``. The view shows no row
until the import writes the version row, so every check the harness makes on what an
import wrote, and every count of a run's rows, reads the base table.

**What every full run also records.** ``import.server.schema_bytes`` is the size on disk
of the schema the run built, read once the run's last invocation has exited: on MySQL
the sizes of the files in the schema's directory under the data directory, on PostgreSQL
the sum of ``pg_total_relation_size`` over the schema's tables, which counts their
indexes and TOAST relations. A run whose server is held to its memory scope also records
``import.server.scope_peak_bytes``, the scope's ``memory.peak``: a fresh start makes a
new scope, so it is the most the server held from the run's fresh start to its end, page
cache included. Each timed run's details record the one-minute load average at its end
(``load_average_1m_at_end``) beside the one at its start, and the environment records
the holdings roots of a holdings scale (``import_holdings``; none at fixture scale,
whose tree is built from the checked-in fixture).

.. _dev_guide_benchmarks_import_postgresql:

**The brand.** ``--brand`` names the server the runs import into: ``mysql``, the
default, the harness's MySQL server, or ``postgresql``, the harness's PostgreSQL server
(``--server-file`` names another, as for ``bench_web``), in the database ``--database
<database>`` names, an option a MySQL run refuses. A run on either times the same
scenario, groups, holdings, workers, warm-up, extra groups and metrics, the server's own
figures in each brand's form (above), each run importing into a schema named alike on
both. The result file is the label's with the brand.

On PostgreSQL the database must exist; the command neither creates nor drops it, and
refuses, naming it, a database the server does not have. PostgreSQL cuts a name longer
than 63 bytes to that length, so before anything is dropped the command refuses a database
name, or a schema name any of its runs would make, that is longer. A copy ``brand_copy``
loaded keeps the MySQL schema's name, which is the name a run of the same scale, side and
session gives its schema, so a run never drops, or copies into, a schema whose comment is
a copy's completion record: the command refuses, naming the schema, before its first run.
Import into another database, or drop the copy deliberately. Each run's configuration
names the PostgreSQL brand, the server's socket directory as its host, the database and
the account running the harness, which the server admits by ``peer``; every ``PG``
variable is removed from the environment the import runs in and ``PGPORT`` set to the
owned server's, so no connection can reach another server. The environment records the
server's version and settings as ``bench_web`` records them, the ``database``, and as
``not_recorded`` what a MySQL run records that a PostgreSQL run does not, with the reason.

``--importers`` and ``--coordinator`` run on either brand, each reading the bundle
registry from the schema it imports into, and record the same metrics. On PostgreSQL the
command refuses ``--register-only``, which is not measured there (a ``--coordinator``
run records the registration's time), ``--reuse-schema``, whose copies are made by the
MySQL schema copy, and ``--workers-sweep``, whose row counts are MySQL statements, each
naming its reason.

The MySQL server runs in its memory scope when the command is given ``--memory-scope``, as
for ``bench_web``: the server is started in its scope, a server already running outside it
is refused with how to start it in it, the command refuses to run while a PostgreSQL
server runs, and the environment records the scope's ``memory.max`` as
``server_scope_memory_max_bytes``. The PostgreSQL server always runs in its memory scope,
so a PostgreSQL command refuses ``--memory-scope``; it refuses to run while the harness's
MySQL server runs or while any other PostgreSQL server of the account runs, as ``bench_web
--brand postgresql`` does, and holds the PostgreSQL server's lock for as long as it runs.
Every import command, on either brand, records ``import_measurement``, the ``memory.max``
of the scope its server was held to, null for none, which a comparison of the brands
requires; a result file refuses imports whose ``import_measurement`` differs from its
earlier imports', or that add one to a file whose earlier imports record none, so imports
with and without the scope never share a file. Each command starts its server if it is
down and stops it when it finishes, so with both servers stopped the brands can be timed
one session after the other, the PostgreSQL server file's budget equal to MySQL's::

    python -m benchmarks.bench_import --scale test --side after --pr <tag> \
        --session m1 --python venv/bin/python --repo-root . --memory-scope --runs 1
    python -m benchmarks.bench_import --scale test --side after --pr <tag> \
        --session p1 --python venv/bin/python --repo-root . \
        --brand postgresql --database <database> --server-file <server file> --runs 1

``compare --brands`` (:ref:`below <dev_guide_benchmarks_brands>`) sets the sessions side
by side.

.. _dev_guide_benchmarks_generation:

What an incremental update run is
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``bench_generation`` times an incremental update: the changed bundles written into the
served schema as an import generation, which the ``obs_general`` view hides until the
generation is switched in. It works on a schema a full import built on the MySQL server,
in place, and takes no ``--brand``. It never
copies the schema, never drops it, and never stops, starts or restarts the owned MySQL
server, so ``bench_web`` can serve the same schema from another process while the update
imports. Start the server first with ``python -m benchmarks.bench_server start``; the
command refuses to run while it is down. A side whose ``opus_import --help`` lists no
``--begin-generation`` cannot make such an update, and the command refuses it before
anything runs. To update a copy instead, make one with ``bench_import --reuse-schema
<schema> --clone`` and name the copy.

``--schema`` names the schema. ``--bundles`` names the bundles to re-import or add, as
the bundle import takes them, or ``--incremental-group SCALE`` names a scale whose import
scenario has an incremental group, and the update re-imports that group, the scenario's
largest bundle. The test scale's group can update a schema of the complete scale.
``--drop`` names bundles to drop, as ``--delete-bundles`` takes them. A bundle both
re-imported and dropped is refused, since a re-import already replaces every row of the
bundle. ``--import-key`` works as it does for ``bench_import``.

The **update** is these invocations of the side's ``opus_import``, each a process of its
own whose ``OPUS_CONFIG`` names the schema, each given ``--timing-json``:

#. ``--begin-generation``, recorded as ``import.generation.begin.wall_s``;
#. the bundle import of the bundles to re-import or add,
   ``import.generation.import.wall_s``;
#. ``--delete-bundles`` of the bundles to drop, when ``--drop`` is given,
   ``import.generation.delete.wall_s``;
#. the side's finalization option, ``import.generation.finalize.wall_s``;
#. the side's validation option, ``import.generation.validate.wall_s``;
#. ``--write-schema-version``, which marks the generation ready to switch,
   ``import.generation.write_schema_version.wall_s``.

``import.generation.update.wall_s`` is their sum: the update's wall-clock, from
``--begin-generation`` through ``--write-schema-version``. The **switch** is two more:

#. ``--switch-generation``, ``import.generation.switch.wall_s``, which a deploy runs
   while the web service is stopped, so it is the service's downtime;
#. ``--purge-generations``, ``import.generation.purge.wall_s``, which deletes the rows
   the switched-out generation alone held, while the site serves.

``import.generation.switch_purge.wall_s`` is their sum. The update and the switch are
each recorded as a run of their own, of kind ``generation_update`` and
``generation_switch``. Each run also records, under its own prefix
(``import.generation.update`` or ``import.generation.switch_purge``), the steps its
invocations' timing files name (``.phase.<step>_s``), the peak resident set and the peak
proportional set size of its invocations' process trees, and the server's counters over
it, as an import run records them. Its details hold every invocation, the schema and the
generation, and an update's hold the bundles each way, as given and expanded, and the
rows the generation added and retired.

Without a mode, the command runs the update and then the switch, recording each run as
it finishes. ``--stop-before-switch`` runs the update alone and leaves its generation
ready to switch; ``--switch-only`` then runs the switch alone on a generation an earlier
command left ready. Each update and its switch leave the schema ready for the next
update, so the command can run several times in place. A result file pins the schema
and the bundles of the updates it holds, so the command checks before any phase runs
that the label's file would take its runs, rather than finish an update it could not
record and leave its generation pending.

Each phase is checked as an import run's invocations are. The bundle import must leave a
row in the pending generation for every bundle it imports; rows the served generation
already holds do not count. After the drop, no dropped bundle may keep a row in the
pending generation. The version row must show the generation begun and writing after
``--begin-generation``, and ready after ``--write-schema-version``. The switch is
refused unless a generation is ready, since the side's switch succeeds doing nothing on
a schema already switched. After the switch the schema must serve the generation, and
after the purge it must not be revertible and must hold no retired row. A run that
fails any of these records nothing.

A result file holds the updates of one schema and one set of bundles: its environment
records the schema as ``generation_schema`` and the bundles as ``generation_update``, and
refuses runs that differ. Every other import run records ``generation_schema`` as null,
so a full import and an update are never mixed in one file; give the update a session of
its own. A switch records no bundles, so it appends beside the update it switched in.

An update into a complete-scale schema, then its switch::

    python -m benchmarks.bench_server start
    python -m benchmarks.bench_generation --scale complete --side after --pr <tag> \
        --session g --python venv/bin/python --repo-root . \
        --schema <schema> --incremental-group test --stop-before-switch
    python -m benchmarks.bench_generation --scale complete --side after --pr <tag> \
        --session g --python venv/bin/python --repo-root . \
        --schema <schema> --switch-only

**Web runs during an update.** ``bench_web --app-cold-only`` serves the schema while the
update imports. What is safe beside which phase:

* **The update's phases**, ``--begin-generation`` through ``--write-schema-version``:
  safe with ``--app-cold-only``. The served generation stays ``ready`` throughout, so
  ``bench_web``'s version restamp, its search-table resets, its memcached restarts and
  its ``warm_search`` all work as on an idle schema, and nothing the update writes is
  visible until the switch. A run without ``--app-cold-only`` is not safe: its db-cold
  pass restarts the MySQL server, which kills the update's connections.
* **The switch**: never beside a web run. It empties the search tables and flushes the
  cache a web run is reading. Every ``bench_web`` command holds a lock file in the owned
  server's data root shared for as long as it runs, and the switch and its purge hold it
  exclusive, as do a ``brand_probe`` session on MySQL and ``brand_copy``'s
  ``load-mysql``, ``drop-reload`` and ``verify``, each taking it without waiting: ``bench_generation`` refuses to switch
  while a web command holds it, and a web command refuses to start during a switch.
  The switch also refuses while anything listens on ``web.toml``'s gunicorn or memcached
  port, which a server started outside the harness would.
* **The purge**: the side runs it while the site serves, but ``bench_generation`` runs
  it straight after the switch, so no web run is beside it.

Give the web runs during the update a session of their own, and run the same scenarios
idle, with the same options, in another session, to compare them. The two commands
share the server, so a web run's counters and statement statistics during the update
count the update's work too; its latencies are the measurement. A scenario issued after
the update has ended measures an idle schema, so choose a run count that ends before the
update does. Start the update first, in the background, then the web runs; stop the web
runs before the switch::

    python -m benchmarks.bench_generation --scale complete --side after --pr <tag> \
        --session g --python venv/bin/python --repo-root . \
        --schema <schema> --incremental-group test --stop-before-switch &
    python -m benchmarks.bench_web --scale complete --side after --pr <tag> \
        --session wu --python venv/bin/python --repo-root . \
        --schema <schema> --app-cold-only --runs 1
    wait
    python -m benchmarks.bench_generation --scale complete --side after --pr <tag> \
        --session g --python venv/bin/python --repo-root . \
        --schema <schema> --switch-only

.. _dev_guide_benchmarks_prototypes:

What a prototype run is
~~~~~~~~~~~~~~~~~~~~~~~

A schema option can be measured on real data before the application uses it: the option is
built as a **prototype** on a copy of a finished schema on the MySQL server, and
``bench_db --option-probe`` (below) times the statements the application would issue
against it beside the ones it issues. ``option_prototypes`` builds one copy per command,
with ``--source`` naming the schema to copy, ``--target`` the copy and ``--option`` what
is added to it:

``none``
    Nothing: the copy alone, which the prototypes' copies are compared with, so that
    every schema compared is laid out the same way.

``default_rank``
    Each observation's place in the default sort order, ``(time1, opus_id)``, in a
    keyed column of the base table holding ``obs_general``'s rows: one ``ALTER TABLE``
    adds ``default_rank INT UNSIGNED`` and its key, and one ``UPDATE`` writes each row's
    ``ROW_NUMBER() OVER (ORDER BY time1, opus_id)``. Where ``obs_general`` is a view, the
    view is then created again listing the column, by the import's own
    :meth:`~opus_import.importdb.mysql.ImportDBMySQL.create_obs_general_view` given
    ``obs_general.json``'s columns with the rank declared after them. A copy whose view
    lists other columns than those is refused before anything is changed, so the view
    made again cannot differ from the copied one silently.

``facet``
    A narrow table, ``obs_facet``, keyed by ``obs_general_id``, holding each
    observation's value of every mult field whose ``field_type`` is ``mult_idx``,
    ``flag_yesno`` or ``flag_onoff`` and whose table holds one row per observation:
    ``obs_general`` and each table whose primary key is ``obs_general_id`` alone. Each
    column is named by its field's qualified name and has the type the import gives a
    mult id. The columns come from the import's own field metadata
    (:func:`opus_import.mult_fields.packaged_mult_columns`), so a list column, held in a
    junction table, and a field of a table with several rows per observation have none.
    The table takes the statistics sample the import gives every table it creates
    (``STATS_SAMPLE_PAGES``). One ``INSERT ... SELECT`` fills it from ``obs_general``
    left joined to each of those tables; a field whose table the copy lacks is left out,
    and the run's details name it.

The source is only read, and is refused unless it serves every row it holds: its
``schema_version`` row records no pending generation (even one with no rows yet) and no
switch that can still be reverted, and its ``obs_general`` view has no condition. A
prototype on a schema that hides rows would measure rows no visitor sees, and the rank's
view, made again, would lose the condition.

The copy is made with ``schema_copy.clone_schema``, views included, laid out as the
import lays out a schema (``defer_keys``): each table is created with its primary key
alone, filled in primary-key order, then given its secondary keys, each built sorted from
the rows already there, and last its foreign keys. A copy whose secondary keys were
instead built by the rows' inserts would have fragmented keys, and a change buffer whose
merging would fall into the cold timings, which the import's own schema has neither.
Once the option is built, the server is restarted once with ``innodb_fast_shutdown = 0``,
so InnoDB merges its change buffer and writes every page before anything is timed, and
the setting is put back.

Each step is timed (``clone_s``, then ``alter_s``, ``fill_s`` and ``view_s`` or
``create_s`` and ``fill_s``, their sum ``build_s``, and the restart's ``settle_s``), and
the option's cost in bytes is read after ``ANALYZE TABLE`` with the statistics cache off.
For the rank the figure to report is ``key_bytes``, the key's own size from InnoDB's
persistent statistics; the change in the base table's data and index bytes
(``data_bytes``, ``index_bytes``, each side read after ``ANALYZE TABLE``) is kept beside
it, and counts the table's rebuild too, since the ``ALTER`` rebuilds the table when it
adds a column and a key together. For the facet table the figures are its data and index
bytes and its column count. The metrics are under ``prototype.<option>.`` in a run of kind
``prototype``, which ``compare`` does not compare. The label's environment then names
the copy as its schema, so ``bench_db`` and ``bench_web`` given the same label measure the
copy. The prototype is built by the harness's own process, with the import code of the
checkout the harness runs from, so the side given must be that checkout::

    python -m benchmarks.option_prototypes --scale complete --side after --pr <tag> \
        --session rank --python venv/bin/python --repo-root . \
        --source <schema> --target <schema>_rank --option default_rank
    python -m benchmarks.bench_db --scale complete --side after --pr <tag> \
        --session rank --python venv/bin/python --repo-root . --dump-queries \
        --option-probe

What a web run is
~~~~~~~~~~~~~~~~~

Each scenario is a named sequence of requests issued one after another with one cookie
jar, as a browser issues them; ``benchmarks/web_scenarios.py`` says what each kind of
scenario in ``web.toml`` expands to. A ``pages`` scenario may name a column set from
``web.toml``'s ``[columns]`` table, which its pages ask for in place of the default
columns. Every request carries ``Connection: close``.

One run is two passes over the scenarios. In the **db-cold** pass each scenario is
preceded by emptying the search tables with the side's own option (on a PostgreSQL copy
the harness empties them, below), stopping the application, restarting the database
server cold, starting the application, and restarting memcached. In the **app-cold**
pass each scenario is preceded by the same without the database restart, and is issued
twice, the second time recorded as **warm**.

On MySQL the database restart is a clean one, an exact cold start since the server reads
with ``O_DIRECT`` and keeps no buffer pool dump. On PostgreSQL it is the server's cold
restart (:ref:`dev_guide_benchmarks_pg_scope`), which evicts the data directory from the
page cache, and a start that leaves more of it cached than
``scenarios/brand_probe.toml``'s ``[cold_start.postgresql]`` limit allows fails the run,
naming the figure; each run's details record every cold start under the scenario it came
before, as ``cold_start``: the data directory's files and pages, the pages cached once
the server had stopped, and those cached once the eviction was done.

The application is started
without a request -- the harness waits until every worker has opened the application's
log file and reported itself ready -- because a request would fill the caches the reset
has just emptied. Every cold scenario therefore starts on workers that have served
nothing, and the harness checks the served log to be sure before issuing it.

gunicorn gives each connection to whichever worker accepts it first, so the second
issue of a scenario does not reach the same workers as the first, and a worker meeting a
request for the first time still pays that request's own first-use costs in its
process. So before the warm repetition the harness **warms every worker**: it reissues
the scenario's requests, each with the scenario's cookies, as many copies at a time as
the server has request slots, so that no one worker can take them all, until the served
log shows that every worker has served every request of the scenario, and it refuses the
run when fifty rounds do not get there. The concurrency scenario's requests are warmed
the same way before each half's warm repetition. How many rounds and requests each warm-up took is in
the run's details.

Per scenario and state the run records the wall-clock and each request's latency, the
schema's count of base tables, its views left out, and the workers' peak resident set.
On MySQL it also records the statements executed against the schema and the twenty
statement shapes with the most total latency, from ``performance_schema``'s statement
digests, and from the server's global status its buffer-pool misses, connections,
sort-merge passes, on-disk temporary tables and statements stopped at the execution time
limit. The buffer-pool misses (``Innodb_buffer_pool_reads``) are the reads a request
waited on; they leave out the pages InnoDB's read-ahead brought in beside them, so the
run also records those (``Innodb_buffer_pool_read_ahead``) and every page read from disk
(``Innodb_pages_read``). A cold scan that read-ahead serves shows few misses and many
pages read. A statement stopped at the time limit is recorded rather than refused, since
the application sets that limit on purpose and falls back to a simpler query. On
PostgreSQL the run records none of these, and the environment's ``not_applicable`` names
each, with the reason.

A scenario in which a request fails, or memcached evicts anything, fails the run: a
failed request usually answers sooner than a served one, so a broken scenario would time
as faster, and an eviction means ``memcached_mb`` in ``web.toml`` is too small for the
cache state being measured. The concurrency scenario has many users, each with a session
of its own, issue the fan-out at once, once with a search each and once with the same
search, each half starting from its own reset. It records the latencies of every
request, from which its 95th percentile is computed over all runs together, less the
runs whose own 95th percentile is an outlier (below).

Before starting a side's server, ``bench_web`` gives the schema the version row that
side's web application checks for: it sets the row's version to the side's
``SCHEMA_VERSION``, read through the side's interpreter. Only a ``ready`` row is
restamped (``bench_server.restamp_version`` on MySQL, ``PostgresWeb.restamp_version`` in
``benchmarks/web_postgresql.py`` on PostgreSQL): a row in any other state keeps its
version, which the import still writing the schema will finish it under, and
``bench_web`` refuses to serve it, since only a finished import may set ``ready``. A
table holding more than one row is refused before anything is written. On MySQL a schema
with no row gets one from the side's ``opus_import --write-schema-version``; on
PostgreSQL such a schema is refused. Two sides that serve one schema expect different
versions whenever the change raises it. A side whose code has no version checks nothing
and is left alone. The MySQL schema copy, ``benchmarks/schema_copy.py``'s
``clone_schema``, restamps a copied ``ready`` row the same
way, to the version of the side that will use the copy, and copies any other row as it
is. It creates each of the source's views in the copy once the copy's tables exist,
and after any view it reads, from the source's ``SHOW CREATE VIEW``, with every name the
source schema qualifies qualified by the copy instead and without the ``DEFINER``
clause, so the view reads the copy's tables and the harness's own account defines it. A
string literal in the definition is copied as it is, even when it holds the source's
name. ``bench_db``'s query capture
stamps its schema as ``bench_web`` does before it starts its server.

Before measuring, ``bench_web`` asks the side's settings, in the environment the workers
run in, which cache they chose: it refuses to run on the local-memory fallback or on a
memcached other than its own, and it refuses a run in which memcached answered no lookup
at all.

Two caches answer some requests before a view runs: Django's per-URL site cache, and the
views' own memcached entries. On MySQL the statements-executed count is how to tell which
answered: a scenario answered entirely from a cache executes none.

**What a visitor meets after a deploy.** A deploy warms the common searches once its
workers start (:ref:`user_guide_deployment_warm_search`). ``web.toml``'s ``[warm]`` table has a
flag for each cold state, ``db-cold`` and ``app-cold``, both false; a state whose flag is
true, or that ``--warm STATE`` names (repeatable), ends its reset with the side's
``opus_manage warm_search``, asking the harness's own server, after memcached's restart
and before the scenario. The served-log check comes before the warm-up, whose requests
reach the same workers the scenario then meets. The
warm-up's wall-clock is in the run's details under ``warm_search_s``, and its statements
are not counted in the scenario's, since the statement statistics are emptied after it.
A warm-up that fails fails the run.

``--promotion-carts N`` times a promotion's window before each run's passes: a schema
named after the served one with ``_carry_source`` is made once, holding
``django_session`` and ``cart`` as the served schema declares them, with ``N`` cart rows
naming the served schema's first observations, ``PROMOTION_CART_ROWS_PER_SESSION`` of
them to each unexpired session, an empty copy of each of the two tables to save the
served schema's own rows into, and an empty ``bench_web_promotion_source`` table that
marks it as the harness's. Each run saves the served schema's ``cart`` and
``django_session`` into the copies and puts a row in the mark, in one transaction, then
stops the application, runs the side's ``opus_import --carry-over-sessions-from`` from
that schema into the served one, restarts memcached, and starts the application again,
recording ``web.promotion.carry_over_s``, the carry-over alone, and
``web.promotion.window_s``, from the moment the application is told to stop until it
has started again, every worker having loaded the application. Once the window has
closed, whether or not every step succeeded, the two tables' saved rows replace the ones
the carry-over wrote and the mark is emptied, in one transaction, so every run, on
either side, finds the same tables; neither the save nor the restore is in the window,
and a save that fails stops nothing and restores nothing. A row in the mark therefore
means the schema holds the only copy of the served schema's rows. The rows planted,
fewer than ``N`` when the served schema holds fewer observations, are in the environment
as ``promotion_cart_rows``; the schema is dropped when the command ends, unless a
restore failed, when it is kept and the command fails naming it.

A schema of the source's name without the mark is refused, naming it, and left as it is.
One holding the mark, left by a harness run that did not finish, is dropped before the
source is made; when the mark holds a row, the saved rows first replace the served
schema's and the mark is emptied, in one transaction, and the command says so. A restore
there that fails keeps the schema and fails the command, naming it; its ``saved_cart``
and ``saved_django_session`` hold the rows to put back.

``--app-cold-only`` makes each run the app-cold pass alone, with its warm repetitions,
against a MySQL server already running, so another process can use it meanwhile, such
as an incremental update (:ref:`dev_guide_benchmarks_generation`). The command refuses
to run while the server is down, and never starts, restarts or stops it; without the
option the command starts a server that is down, and stops it again when it finishes. The environment
records the cold states a run's passes reset to as ``cold_states``, and a result file
refuses web runs that differ in them.

A side without ``warm_search``, or whose ``opus_import --help`` lists no
``--carry-over-sessions-from``, skips that step, and the result's ``skipped_steps``
names it (``warm_search``, ``carry_over_sessions``). The environment records the states
that warmed as ``warm_states`` (none on a side without the command) and the cart rows
each promotion asked for as ``promotion_carts`` (none on a side without the option), and a
result file refuses web runs that differ in either, or in ``promotion_cart_rows``.

Every request slot -- each thread of each gunicorn worker -- keeps the database connection
its first request opened, so before it starts gunicorn ``bench_web`` refuses a server
whose ``max_connections`` does not exceed the slots plus the harness's own connections
(``HARNESS_CONNECTIONS`` in ``benchmarks/web_command.py``), naming the template of the
server's configuration to raise it in (``my.cnf.template`` or
``postgresql.conf.template``): a server out of connections would fail requests, and the
run would time the refusals.

.. _dev_guide_benchmarks_web_postgresql:

**The brand.** ``--brand`` names the server the application runs on; on either, a run
times the same application, scenarios and passes. ``mysql``, the default, serves a schema
of the harness's MySQL server, the one ``--schema`` names or the side's newest import
built (above), and refuses ``--database`` and ``--copy``. ``postgresql`` serves one of two
kinds of schema on the harness's PostgreSQL server:

- **A schema an import built**, by ``bench_import --brand postgresql`` or the side's
  ``opus_import`` run directly on the server, served without ``--copy``. ``--database``
  names the database the import built it in, and is required; the schema is the one
  ``--schema`` names or, without it, the one the label's PostgreSQL import result names,
  which must record an import into that database. The command refuses a schema that does
  not exist, one holding the completion record a ``brand_copy`` load leaves (naming
  ``--copy``), and one without exactly one ``schema_version`` row in the ``ready`` state,
  which only an import that finished leaves.
- **A copy** of the side's MySQL schema that ``python -m benchmarks.brand_copy
  load-postgresql --application-layout`` loaded (:ref:`the application layout
  <dev_guide_benchmarks_application_layout>`), served with ``--copy``, which names the
  copy's dump directory. ``--database`` names the database holding the copy,
  ``opus_probe`` unless given; the schema is the one ``--schema`` names or, without it,
  the one the label's MySQL import result names, since a copy keeps the name of the
  schema it copies. The command refuses a schema whose load left no completion record,
  or left one of a single text collation rather than the application layout, naming the
  command that loads it, and a copy that is not the load a clean ``brand_copy verify`` of
  the database recorded, on this server, naming the ``verify`` command to run. The
  harness empties a copy's search tables with one ``TRUNCATE`` of ``user_searches`` and
  ``search_results``, since a run on a copy runs no step of the side's ``opus_import``;
  each identity keeps its place, so a new search's id is above every id the tables held,
  as after the side's own reset, and memcached, which that reset flushes, is restarted
  by every reset of the run anyway.

The result file is the label's with the brand, and the run's scratch directory is ``web``
on MySQL and ``web_postgresql`` on PostgreSQL. On PostgreSQL the application's
configuration names the server's socket directory as its host, the served database, and
the account running the harness as its user, which the server admits by ``peer`` with no
password; its environment carries ``PGPORT`` for the owned server and no other ``PG``
variable. Like every configuration the harness writes, the file is readable by its owner
alone. Before anything is saved or timed, the side's own interpreter is asked which
server, database and schema its application connects to under that file, and the command
refuses, naming what it reached instead, unless it is PostgreSQL, the server the harness
reaches (the same system identifier and postmaster start time), the served database and
the served schema; a side whose application cannot connect there at all, as one without
PostgreSQL support cannot, is refused with its error. The environment's ``replaced_steps``
names the steps the harness does in the side's place: the cold restart, and on a copy the
reset.

On PostgreSQL the harness runs no ``ANALYZE``, ``VACUUM``, ``CLUSTER`` or ``REINDEX`` on a
schema an import built: it is served as the import and the server's own autovacuum left
it. Once per command, before the first run, the environment records
``served_schema_state``, the served schema's physical state summed over its tables, read
from ``pg_class`` and ``pg_stat_all_tables`` without scanning a table: the table count,
the heap, index and total bytes, ``reltuples``, ``relpages``, ``relallvisible`` and their
ratio as ``all_visible_fraction`` (null for a schema without pages), the live and dead
tuples the statistics count, the tables never analyzed (by hand or by autovacuum), and the
tables whose ``reltuples`` is still unknown. It describes what was served, for either kind
of schema, and neither refuses a run nor is compared.

On PostgreSQL the command refuses ``--promotion-carts``, since the harness makes a
promotion's source schema, and saves and puts back the served schema's sessions and cart
rows around it, with statements of MySQL alone, and ``--app-cold-only``, which serves a
schema beside an incremental update that ``bench_generation`` makes on MySQL alone,
while a web run on PostgreSQL holds the server's lock for itself and restarts the server
cold; both refusals are recorded in ``not_applicable`` with their reasons. It refuses to
run while the harness's MySQL server runs, holds the PostgreSQL server's lock for as long
as it runs, and starts the server if it is down, stopping it again when it finishes.

**A schema an import built keeps what the runs write**, on either brand: no rows
are saved or put back around the command. **A copy ends a command as it began.** The
application writes ``user_searches``,
``search_results``, ``cart`` and ``django_session``, and the harness writes the version
row. Before the first run, the command makes a schema named after the copy's with
``_bench_web_saved``, holding a table like each of those the copy has (and
``schema_version``), a table of their identity sequences' states, and an empty
``bench_web_saved_mark`` table that marks it as the harness's; then, in one transaction,
it copies each table's rows and each sequence's state into it and puts a row in the
mark. When the command ends, however it ends -- a failed request, an interrupt, or a
termination or hang-up signal, which the command turns into an exit while the copy is
saved -- the saved rows replace the copy's, each sequence is set back, and the mark is
emptied, in one transaction; each table is then analyzed and the schema dropped. A
restore that fails keeps the schema and fails the command, naming it. A schema of that
name without the mark is refused and left as it is. One holding the mark, left by a
command that did not finish (one killed outright, or whose restore failed), is dropped
by the next command on the copy before its save; when its mark holds a row, its rows
are put back first, in one transaction, and the command says so, or, if they cannot
be, the command stops before any run and says how to put them back by hand. While the
mark holds a row, ``brand_copy load-postgresql --replace`` refuses to drop the copy.

**The memory each server held.** The MySQL server runs in its memory scope when the
command is given ``--memory-scope``: it is started there (``bench_server start
--memory-scope``), a server already running outside that scope is refused, and the
command refuses to run while the PostgreSQL server runs. The PostgreSQL server always
runs in its memory scope; one already running is refused unless its scope holds it to
the budget the command's configuration names. Either way the environment records the
scope's ``memory.max`` as ``server_scope_memory_max_bytes``, and each run's details
record, as ``memory_scope``, that limit and the largest ``memory.peak``
the run's own work reached. A restart makes a new scope, whose peak starts again, and
``memory.peak`` cannot be reset otherwise, so the scope is first read just after the
run's first database restart; it is read again just before and just after each later
restart, and when the run ends, and ``since`` is ``first_restart``. A run that never
restarts the server (``--app-cold-only``) reads it when it starts as well, so its peak
is the scope's since the server started, and ``since`` is ``server_start``. Without
``--memory-scope`` a MySQL command records none of these. Every web run records the
schema served as ``served_schema`` and
``web_measurement``: the scope's ``memory.max``, the schema served, on PostgreSQL the
kind of schema as ``served_origin`` (``import`` or ``copy``) and its database as
``served_database``, the PostgreSQL copy, and the memory budget, each null where there
is none. A result file refuses web runs whose ``web_measurement`` differs from its
earlier ones', or that add one to a file whose earlier web runs record none or record
other keys, so runs with and without the scope, on two schemas, on a schema an import
built and a copy, or on two copies never share a file; import runs record none and
share any.

To time both brands on the schemas their own imports built, at test scale, stop the
PostgreSQL server and time MySQL in its scope, then stop MySQL and time the PostgreSQL
import's schema, giving each brand's sessions names of their own::

    python -m benchmarks.pg_server stop
    python -m benchmarks.bench_server start --memory-scope
    python -m benchmarks.bench_web --scale test --side after --pr <tag> \
        --session m1 --python venv/bin/python --repo-root . --schema <MySQL schema> \
        --memory-scope --runs 3
    python -m benchmarks.bench_server stop
    python -m benchmarks.bench_web --scale test --side after --pr <tag> \
        --session p1 --python venv/bin/python --repo-root . \
        --schema <PostgreSQL schema> --brand postgresql --database <database> --runs 3

To time a copy of the MySQL schema instead, give the PostgreSQL command the MySQL
schema's name with ``--schema``, the copy's database with ``--database``, and ``--copy
<dump directory>``. ``compare --brands`` (below) sets the sessions side by side.

.. _dev_guide_benchmarks_thread_sweep:

**A thread sweep** chooses the threads per worker rather than measuring a change. Three
options change what a run serves and issues, each recorded in the environment, so a
result file holds runs of one setting only:

``--threads N``
    gunicorn's threads per worker in place of ``web.toml``'s, with as many connections
    per worker; ``server_model`` names it.

``--users N``
    The concurrency scenario's simulated users in place of ``web.toml``'s, recorded as
    ``concurrency_users``. Give at least twice the largest number of request slots the
    sweep reaches, so that every setting is saturated.

``--concurrency-only``
    The concurrency scenario alone, without the sequential scenarios, recorded as
    ``concurrency_only``.

Give each thread count a session of its own, and the same users to each; ``compare
--sweep`` (below) prints them side by side::

    python -m benchmarks.bench_web --scale test --side after --pr <tag> \
        --session t2 --python venv/bin/python --repo-root . --schema <schema> \
        --threads 2 --users 64 --concurrency-only --runs 3

What bench_db records
~~~~~~~~~~~~~~~~~~~~~

``bench_db`` measures a schema of the MySQL server and takes no ``--brand``. It first
empties the search tables with the side's own option, since the searches an earlier web
run stored are not part of what the import wrote. Then, after ``ANALYZE TABLE`` on every
table, with the statistics cache off: each table's data
and index bytes, exact row count and index count, and the largest ``id`` of each mult
table that has an ``id`` column; the schema's totals, its ``FULLTEXT`` tablespaces, and
its size against the buffer pool; the size of ``preview_images`` beside the data of the
base table holding ``obs_general``'s rows, read from ``obs_preview`` or, on a schema
without that table, from that base table, and the table it was read from; and the
per-index usage counters.
``--ascii-columns`` counts the non-ASCII values of every column whose form type is
``STRING``.

``--dump-queries`` runs each scenario's requests once with the server's general log on,
writes each request's statements to ``queries_<side>.sql`` in the session's scratch
directory, and replays them at once on one connection: reads are planned with ``EXPLAIN
ANALYZE`` five times and with ``EXPLAIN FORMAT=JSON``, statements that set connection
state are executed, and other writes are never run. The capture is taken from a
gunicorn of one worker with one thread rather than ``web.toml``'s: the application loads
some lookups into its process the first time a request needs them, and a thread its
database connection's settings, so with several workers which request carries those
statements would depend on which worker the request reached. With one, the same commit
captures the same statements every time. A request that fails stops the capture, since
its statements are not the scenario's.

Each request's block gives two metrics. ``time_s`` is the block's time, the sum of its
planned statements' times; each statement is executed five times, so the block has five
times, whose median is the metric and whose range over that median is its spread, with
all five kept in the run's ``samples``. ``rows_examined`` is the sum of the rows its
statements examined, which does not change between executions. Two sides' blocks are
compared by the request that issued them however their statements differ, and every
statement's plans are kept whole in the run's details. Each execution's plan is also
recorded by its **shape**: the ``EXPLAIN ANALYZE`` tree's iterators and the tables,
indexes and conditions they name, without estimates, measurements or numbers, named by
the start of its SHA-256 digest. Another join order or access path is another shape;
another search's rows or another literal is not. A capture names the
tables of the commit and session that made it, so it is replayed only there.
``benchmarks/scenarios/queries.sql`` is a copy kept for a reader, written by
``--commit-capture``; nothing replays it.

``--resort-probe``, given with ``--dump-queries``, times the broad search's re-sort in
two shapes after the replay, on its connection (``benchmarks/resort_probe.py``). The
**captured** shape is the ``SELECT`` with which the re-sort scenario's re-sorted request
built its search: the search's predicate evaluated again, its rows numbered in the
requested order. The **generated** shape is that ``SELECT`` with its ``WHERE`` clause
replaced by a join to the ``search_results`` rows of the search the scenario's
default-order request read, so it numbers the built search's rows in the requested order
without the predicate. The probe writes the generated statement into no capture file.
Each shape's ``SELECT`` runs under ``EXPLAIN ANALYZE`` five times, the two shapes taking
turns, and neither is run as a write. After the timed runs each shape's rows are counted
once, exactly, by ``SELECT COUNT(*)`` over it, since ``EXPLAIN ANALYZE`` prints a large
row count rounded (``rows=1.38e+06``). The metrics are under ``db.resort_probe.broad.``:
for each shape, ``time_s``, the median time of its ``EXPLAIN ANALYZE``, with the five
times in the run's ``samples``; ``analyze_ms``, the median time to the last row its top
iterator reports; ``rows_returned``, the exact count, and ``rows_examined``, from the
plans; then ``result_count``, the built search's stored count; ``ratio``, the generated
shape's ``time_s`` over the captured one's; and ``valid``. The run's details keep both
statements, every execution's figures (the rows each plan reports returned among them)
and the last ``EXPLAIN ANALYZE`` tree of each. The measurement is valid only when both
shapes' exact counts equal the built search's result count, that count is not zero, and
both plans examined rows in every execution; otherwise ``valid`` is 0, the details say
why, and the command exits with an error after recording the run. A probe that cannot
run -- a capture without the re-sort scenario's blocks, a re-sorted request that built
no search, or a statement the server refuses -- is recorded the same way, with the error
as its problem, so the run's other measurements are kept.

``--option-probe``, given with ``--dump-queries``, times the statements each prototyped
schema option (:ref:`dev_guide_benchmarks_prototypes`) would answer with, after the
replay (``benchmarks/option_probe.py``). Each request it covers is a **pair** of shapes:
the **captured** shape, the ``SELECT`` the application issued, from the capture; and the
**prototype** shape, the ``SELECT`` the option would answer with, generated from it and
from the built searches' ids and written into no capture file:

* for ``default_rank``, the empty search's first and last pages
  (``pages.empty/page_1`` and ``pages.empty/page_last``) read as a range of
  ``obs_general.default_rank`` with no search built, in place of a range of the search's
  ``search_results`` rows (``empty_page_1``, ``empty_page_last``); and the broad search's
  build (``search.broad/result_count``) numbering its rows by ``default_rank`` in place of
  ``(time1, opus_id)`` (``broad_build``);
* for ``facet``, each mult count of the ``mults.broad`` and ``mults.selective``
  scenarios whose column ``obs_facet`` holds, counted from ``obs_facet`` joined to the
  search's ``search_results`` rows in place of the column's own table
  (``<search>.mults_<slug>``). A ``mults`` scenario asks for the default widgets' counts
  and those of ``web.toml``'s ``[mults] widgets``, a widget on a child table among them.
  A count of a column ``obs_facet`` does not hold, such as a list column's, is not
  probed, and the details say so.

Where the schema does not carry an option -- no ``default_rank`` column in
``obs_general``, no ``obs_facet`` table -- the option's captured shapes are timed alone
and the details say the option was skipped; that is not a failure, so a floor session on
a copy without either option (``--option none``) measures the captured shapes' noise.

Each shape is timed from a **cold start**: the server is restarted, and the shape's
``SELECT`` runs under ``EXPLAIN ANALYZE`` once on a connection opened after the restart,
its cold time, then five more times on that connection, whose median is its warm time.
``--option-probe-rounds`` times every shape that many times over, a restart before each.
Each round gives one value of each figure -- for the warm figures, the median of its
round's executions -- and the metric is the median of those values, which the run's
``samples`` keep under its name; every execution is in the details. Then each shape's rows
are read once: a page or a count is fetched and compared with the other shape's row for
row (a page in order), and a build, too large to fetch, is reduced on the server to its
row count, ``SUM(sort_order * obs_general_id)``, and the ``BIT_XOR`` of the first 64
bits of ``MD5(CONCAT(sort_order, ',', obs_general_id))``, so two builds agree only when
they number the same observations alike. (A ``CRC32`` would not do for the hash: a CRC is
affine over XOR, so two rows exchanging their numbers can leave an XOR of CRCs as it was.)

The metrics are under ``db.option_probe.<option>.<pair>.``: ``cold_s``, ``warm_s``,
``cold_analyze_ms`` and ``warm_analyze_ms`` (the time to the last row the top iterator
reports), ``rows_examined`` and ``rows_returned``, all of the shape the schema answers
the pair with -- the prototype shape where it carries the option, the captured one where
it does not. ``compare`` therefore compares a floor session on a copy without the
option (``option_prototypes --option none``) with a run on a prototype's copy pair by pair,
and judges a pair's ``cold_s`` against the captured shape's floor. Where the prototype
shape is timed, the captured shape's figures on the same copy are under ``.captured.``,
beside ``cold_ratio`` and ``warm_ratio``, the prototype's time over the captured one's:
the cross-check of the comparison, measured on one schema in one session. Each pair
records ``valid``, and each option ``db.option_probe.<option>.valid`` and
``db.option_probe.<option>.carried``, 1 where the schema carries its prototype. A pair is
not valid when a shape returned no rows, when the two returned different numbers of rows,
different rows or a different numbering, or when a statement failed in any round; such a
pair records ``valid`` at 0 and no other metric, so nothing ``compare`` judges comes from
it. An option whose captured shapes the capture lacks is not valid as a whole. The
details keep each pair's statements, every execution's figures and the last ``EXPLAIN
ANALYZE`` tree of each shape, invalid pairs' included. A run holding a probe that is not
valid is recorded, and the command then exits with an error naming every problem.

Before anything runs, the probe is refused when the label's result file holds a
``prototype`` run of an option the schema does not carry -- a wrong label, a wrong
``--schema``, or a view that was not made again -- since that option's pairs would
otherwise be timed in their captured shape under the names the prototype's figures take.

Result files
------------

Everything a command measures goes into the **results directory**, one file per label::

    <date>_<tag>_<side>_<scale>_<brand>_<session>.json

holding ``{"format", "environment", "runs"}``. The environment records the commit and
whether the checkout had changes, the interpreter, the side's schema version (null for
code that has none), the server's version and settings,
the machine, and what the web runs ran against; a command refuses to add runs from
another commit or server to a file. Each run records its kind (``import``, ``db`` or
``web``), the one-minute load average when it started, its metrics, and its details.
A metric's name says which way is better: one ending in ``_per_s`` is better higher,
every other is better lower. Raw logs, profiles and query captures go under
``benchmarks/scratch/<session>/``, which is not committed.

The results directory is ``[results] root`` in ``benchmarks/scenarios/server.toml``,
outside the repository like the servers' directories, and holds the floors files too.
Neither is committed: most of a result file is diagnostics -- every captured statement's
plan, each scenario's top statements, the index-usage snapshot -- that a reader can
regenerate from the commit it names. What a change carries is the comparison table in
its description, which names the result and floors files it came from.

Comparing two sides
-------------------

How many runs each side makes is fixed before anything is measured. Per side, and for
a web metric per state:

.. list-table::
   :header-rows: 1

   * - Metric
     - Fixture scale
     - Test scale
     - Complete scale
   * - An import metric (``bench_import``)
     - 3 runs
     - 1 run; 3 on a repeat
     - 1 run
   * - A web metric (``bench_web``)
     - 5 runs
     - 3 runs; 5 on a repeat
     - 1 run; 3 where the comparison judges one
   * - A plan time (``bench_db``)
     - 5 executions
     - 5 executions
     - 5 executions
   * - A floor session (below)
     - 3 import, 5 web
     - 3 import, 5 web
     - 1 import, 3 web

A test-scale comparison is **repeated** at the larger counts only when the change in the
metric it sets out to improve lands within twice that metric's floor; the repeat
replaces both sides' earlier runs of the metric rather than being pooled with them. The
scenario files' ``runs`` and ``web.toml``'s ``[runs]`` are the floor-session counts,
so a comparison passes ``--runs`` to each command.

Measure the two sides **in one session on one machine**. Check the base out beside the
change as a second worktree, install each into its own virtual environment, and
alternate the sides' runs: ``A B B A`` for imports (repeated and cut off at the count),
each side importing into its own schema; then ``A B B A`` for web runs when both
imported, or ``A B A B`` against one shared schema when the change leaves the import
alone. A change whose only effect on the schema comes from finalization is measured on
copies instead: the base imports once with ``--stop-before-finalization``, and each
side runs ``bench_import --finalize-only --reuse-schema <that schema>``, which copies it
into a schema of the side's own and runs that side's finalization sequence on the copy;
the side's result file then names the copy, which its ``bench_db`` and ``bench_web``
measure. Then, with the shell variables ``before`` and ``after`` naming the two sides'
result files, ``floors`` the floors file of their scale, all in the results directory,
and ``target`` the metric the change sets out to improve (``--target`` may be given more
than once; a metric not named is only reported or guarded, never judged improved)::

    python -m benchmarks.compare "$before" "$after" --floors-file "$floors" --target "$target"

prints each metric's medians, change, spreads, maxima, floor (as a fraction and in the
metric's units) and verdict, for every target and guard, every metric only one side
holds, and every other metric whose change is larger than its floor; it says how many it
left out, and ``--all`` prints them too. ``compare`` refuses two results whose server model, server
ownership, cache backend, brand, concurrent users, MySQL buffer pool size or imports'
memory limit (``import_measurement``) differ, two of different scales, the after file given
first, a target neither file holds, and a floors file of another scale or brand. Its
module docstring defines the statistics:
medians over runs, the spread as the range over the median, the change relative to the
before median, and the verdict, which counts a change as an improvement only beyond the
floor and as a regression only beyond the floor plus five percentage points.

A replayed statement whose plan took more than one shape, between one side's ``bench_db``
runs or between the executions of one run, is listed under the table with the shapes each
run's executions took. Its block's rows stay in the table whatever their change, and their
verdict says the plan changed: a median over executions of two plans describes neither of
them, and can show as a regression, an improvement or nothing, by how the executions fell.
The statement is matched across runs by its block, its place in the block, and its text
with its numbers set aside. A plan changing between the sides is not flagged, since the
sides may plan differently by design.

**A thread sweep** (:ref:`made by bench_web <dev_guide_benchmarks_thread_sweep>`) is the one set of results
whose ``server_model`` must differ, so it has a command of its own, which takes two or
more result files::

    python -m benchmarks.compare --sweep "$t2" "$t4" "$t8"

prints one table, a column per result in order of thread count and a row per metric,
each cell the median and the spread, and judges nothing. It accepts the files only when
they are of one change, side and scale, their ``server_model`` differs in the thread
count alone, and every other environment entry is the same in all of them; each run's
load average is recorded with the run, so it may differ. It names any other entry that
differs and refuses.

.. _dev_guide_benchmarks_brands:

**Two brands** (timed by :ref:`bench_web <dev_guide_benchmarks_web_postgresql>` or
:ref:`bench_import <dev_guide_benchmarks_import_postgresql>`) are not a before and an
after, so they too have a command of their own, which takes one or more sessions of each
brand::

    python -m benchmarks.compare --brands "$m1" "$p1" "$m2" "$p2"

compares the files' web runs when every file holds web runs, their import runs when every
file holds import runs, and both when every file holds both; files of which neither is
true are refused. For web sessions it prints a table of the sessions -- each file's
server, the schema it served (on PostgreSQL whether an import built it or it is a copy,
and its database), its runs, the range of their load averages, the scope's
``memory.max``, the largest
``memory.peak`` and the most pages a cold start left cached -- then a row for every web
metric both brands recorded: each brand's median of its sessions' medians, its number of
sessions and its spread (the range of its
sessions' medians over that figure, or one session's own spread over its runs), the
ratio of PostgreSQL's figure to MySQL's, and whether the two are **apart**: ``yes`` when
neither brand's range of session medians overlaps the other's, ``no`` when they overlap,
and ``too few sessions`` when either brand has fewer than two. Under it, the metrics only
one brand recorded are counted by kind, the MySQL server counters among them. It judges
nothing. It accepts the files only when each is given once, they are of one change, side
and scale, there is
a session of each brand, each records ``server_scope_memory_max_bytes`` and
``served_schema`` (a MySQL session timed without ``--memory-scope`` records no
``server_scope_memory_max_bytes``),
they share the commit, the scenarios, the cold and warm states, the server model, the
cache and its size and the memory limit, their web runs were sized from one memory
budget, as each file's ``web_measurement`` records it, each PostgreSQL session records
the kind of schema it served, each server's sessions served one schema, the two servers
served one schema unless either served a schema an import built (which is named after
its own import's session, so a MySQL import's and a PostgreSQL import's schemas differ in
name), and the PostgreSQL sessions that served a copy served one copy; it names what
differs and refuses. A PostgreSQL web session is named by the kind of schema it served
as well as its brand and version, so one PostgreSQL server's sessions on a schema an
import built and its sessions on a copy are two servers of one comparison; beside MySQL
or another PostgreSQL version, one version's sessions that mix the two kinds are
refused.

For import sessions it prints a table of the sessions -- each file's full import runs
(the warm-up, an unfinalized import and a finalize-only run are not ones, and none of
their metrics enters a figure), the range of their load averages at their start and at
their end, the scope's ``memory.max`` and the most pages a PostgreSQL cold start left
cached -- then a headline table of the run's wall time, its bundle imports and
finalization, the rows per second, the largest bundle alone, the incremental group and
its copy, the import's peak memory, the server scope's peak and the schema's bytes on
disk after the import, then a table of every phase, step and invocation both brands
timed, each line as a web metric's is, and under them the import metrics only one brand
recorded, counted by kind. It judges nothing. It accepts the files only when each is
given once, they are of one change, side and scale, there is a session of each of two
servers, each holds import runs and records an ``import_measurement`` naming a scope's
``memory.max`` (a MySQL session timed without ``bench_import --memory-scope`` names
none), and they share the commit, the import scenario and holdings, the ``[import]``
keys, the skipped steps, the importer and coordinator counts, and the memory budget and
limit; it names what differs and refuses. On either kind of run it also refuses sessions
of one server that ran with different MySQL buffer pool sizes, since a MySQL server
started in its memory scope has a smaller pool than one started without it.
A test-scale import is a few minutes of mostly fixed costs, so its figures show where the
brands differ rather than what a complete import would take.

A spread leaves out an **outlying run**: one more than three robust standard deviations
(1.4826 times the median absolute deviation) from its session's median. The median every
comparison is made on is barely moved by one such run, so the run does not set the noise
either; the median itself is still taken over every run. Fewer than three runs, or runs
more than half of which equal the median, have no outliers, and session medians are never
left out.

Noise floors
------------

A **floor session** runs the full harness on one commit, with no changes in the
checkout, and ``compare`` refuses sessions of different commits. Two are taken at a scale, and
``python -m benchmarks.compare --floors <session files>`` writes that scale's floors
file into the results directory and names the metrics the two disagree on; where they disagree, check the recorded
load averages, take a third, and run the command again over all three. A metric's floor
is the largest of the sessions' spreads and of the range of their medians over the
median of those medians, a fraction of the metric's median; a metric three sessions
still disagree on is marked noisy. The file records how many runs each session left out
of its spread as outliers.

Each floor is also kept in the metric's own units (``floor_abs``): the widest range of a
session's runs, outliers left out, or the range of the session medians. Small times
scatter by a roughly fixed amount whatever their size -- a few milliseconds of scheduling
on a web request, a fraction of a millisecond on a planned statement -- so a fraction
measured on one median does not carry over to a much smaller one. The file records each
family's **jitter** (``import``, ``db``, ``web``, and the option probe's own,
``db.option_probe``, whose cold times would otherwise raise every ``db`` time's floor):
the median ``floor_abs`` of its
time metrics. Sessions agree on a metric when their medians lie within the widest range
of a session's runs or, for a time metric, within its family's jitter where that is
larger. Every metric any session recorded gets a floor, and
one that some session lacks is listed, with the sessions that lack it named in the
file. A later comparison judges a metric against the largest of its floor, its absolute
noise (``floor_abs``, or for a time metric its family's jitter where that is larger)
over the before median, and the before side's own spread. A metric the floors file has no
entry for -- a scenario added after the floor sessions -- is judged against the before
side's spread and, for a time metric, its family's jitter over the before median.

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

The copy
~~~~~~~~

``python -m benchmarks.brand_copy ACTION --dir DIR`` works in a **dump directory**,
which holds everything one copy needs and nothing that belongs in the repository:

``dump --schema S``
    With MySQL running, reads the schema without changing it: ``definition.json``
    records every base table's columns, types, nullability, character sets, collations
    and keys, and every view; ``rows/`` holds each table's rows in primary-key order in
    a text form both servers' bulk loaders read. The directory and ``rows/`` are made
    readable by their owner alone, and every file is created that way. A table, view or
    key whose name holds a dot is refused, as is a primary key with a descending part.
``profile``
    With MySQL running, measures the **text profile** the translator reads,
    ``text_profile.json``, and the facts behind it, ``text_profile_facts.json``. For
    every column of every table and view the profile gives its nullability and its
    order class: ``bytes`` when the byte order of its stored values is MySQL's order,
    ``upper`` when the byte order of their upper-cased values is, ``differs`` when
    neither is (and for every JSON column), ``unmeasured`` for a text column that holds
    no value but NULL, so that nothing could be measured, ``enum`` for every ``enum``
    column, and ``not_text`` for every other column. Each text class is measured on the
    stored values, read in MySQL's own order. A view's column takes the class of the
    column of its name in the table the view reads. It refuses a source schema whose
    tables no longer hold as many rows as the dump wrote of them, naming each table, and
    a ``--profile`` naming a file of the dump.
``load-postgresql``
    With PostgreSQL running, loads the dump into a schema of the source's name in the
    database ``--database`` names (``opus_probe`` unless given); ``--replace`` drops
    that schema first, and refuses while a web run's saved rows of the copy wait to be
    put back. A ``--profile`` of another schema than the dump's is refused, here and by
    ``verify``. ``--text-collation NAME`` gives every text column, and so every
    index on text, that collation instead of ``C``, to measure what linguistic
    comparison costs; a name the server's ``pg_collation`` lacks, or one a ``COLLATE``
    clause does not find outside the copy's schema, is refused before anything
    changes. With ``--icu-locale LOCALE`` the load creates collation ``NAME``
    itself, with provider ``icu`` and that locale, in the copy's schema before any
    table, so it goes with the schema; ``--nondeterministic`` makes it nondeterministic,
    so that strings the locale's strength does not tell apart compare equal, as MySQL's
    case- and accent-insensitive collations compare them: ``--text-collation ci_ai
    --icu-locale und-u-ks-level1 --nondeterministic`` ignores case and accents. The load
    refuses ``--nondeterministic`` without ``--icu-locale``, a name the database already
    gives a collation outside the copy's schema, a locale ICU cannot validate, and a
    server built without ICU, before the copy's schema changes. A nondeterministic
    collation changes what some statements may do: PostgreSQL refuses ``ILIKE``, regular
    expressions and ``SIMILAR TO`` on its columns, and a B-tree index on them cannot
    deduplicate its entries. The collation changes neither the text profile nor the
    translation, so those statements fail in a session as errors.
    ``--logged-rows`` writes every row and index to the WAL (see below).
    ``--application-layout`` loads the copy in the **application layout**, the schema
    the web application runs on (see below), in place of one collation; it refuses
    every collation option, even ``--text-collation C``. A view reading a table of
    another schema is refused before the schema changes.
``load-mysql``, ``drop-reload``
    With MySQL running, loads the same files into a new MySQL schema, the reload, by the
    same work, so that the two loads can be compared, and drops it again. Each holds
    ``web_runs.lock`` in MySQL's data root exclusive while it changes the reload, and is
    refused while a ``bench_web`` command, a generation switch or a probe session holds
    it.
``verify``
    With both servers running, checks the source, the reload and the PostgreSQL copy in
    ``--database`` together, and fails, naming what is absent, unless all three exist.
    It streams every table from each and reduces it, by one piece of code, to its row
    count and a checksum per column of values read in a form that keeps every bit, and
    compares the reload with the source row by row on the MySQL server itself, which no
    driver's reading of a value can mislead. It checks that each copy has every key,
    unique key, foreign key and view of the dump under the name its load gives it (and
    on PostgreSQL every ``upper()`` twin, a B-tree indexing at each position what its
    load built there, every index valid and every foreign key validated), that both
    loads ran to their end, from the dump as it is now, and that every text column has
    the collation its load recorded, by name and by the definition the catalog gives it;
    for a copy in the application layout, that each column has the type and collation
    of its class, as the dump gives the classes now, every index is a B-tree, and the
    stored text still fits the layout. No check compares text under the copy's
    collation, so each means the same under a nondeterministic one. A difference fails
    the command and names the copy and what differs. The result is written to
    ``verified/DATABASE.json`` in the dump directory. It holds MySQL's
    ``web_runs.lock`` and the PostgreSQL server's harness lock from before it deletes the
    old record until it has written the new one, so no load or drop changes a copy while
    it is read. It refuses a PostgreSQL copy whose rows a web run saved and did not put
    back, before it deletes anything: the copy then holds what that run wrote, and the
    ``bench_web`` command that puts the rows back, which the refusal names, needs the
    old record. A MySQL web run changes the
    schema it serves -- it empties the search tables and writes sessions -- so a copy
    is verified against its source before that source is served, or against a source
    restored from the dump.
``sizes --server source|reload|postgresql``
    Prints a copy's rows and bytes per table.

Each load records its timings, phase by phase, as a ``brand_load`` run in the label's
result file of its server's brand, and takes the label options every command takes. A
label whose result file would refuse the run is refused before the copy changes, and a
load refused by any check keeps the copy's verification. A
PostgreSQL load's details also record its text collation, by name and as the catalog
defines it (schema, provider, locale, whether deterministic, and the provider's collation
version), which its completion record holds too, whether its rows were logged, and the
WAL it wrote, in all (``wal_bytes``) and by phase (``wal_phase_bytes``: the rows, with
the creation of the schema, of a collation the load creates, and of the tables; the
indexes; the ``upper()`` twins; the foreign keys, with their validation; the views; the
identity restarts; and the settling), which the command also prints. The PostgreSQL
table layout -- types, collations, indexes, twins, foreign keys, views and every name --
is the import's own (``opus_import.importdb.pg_layout``, see
:ref:`dev_guide_import_db_pg_layout`), which ``benchmarks/brand_copy/_pg_layout.py``
reads the dump's MySQL catalog for; the harness keeps only what a copy alone needs: the
rows, the checks of what they hold, the index builds' memory, the timings and the
settling. The type map keeps every value as MySQL stores it: an integer takes the
signed type of its declared width (``tinyint`` and ``smallint`` ``smallint``,
``mediumint`` and ``int`` ``integer``, ``bigint`` ``bigint``), except
``obs_files.size``, which is ``bigint``, and ``import_bundle.bundle_number``, which is
``integer``; a load refuses, before it reaches a server,
naming each column, a dump holding an integer, or an identity whose restart, past the
largest its type holds; ``float`` is ``real``
and ``double`` is ``double precision``; ``char`` and ``varchar`` are ``varchar`` and
the text types ``text``, every text column in the load's one collation (in the
application layout, the type of its class, below); an ``enum`` is
an enum type of the same members in the same order, so both servers sort it by member
position; ``datetime`` and ``timestamp`` are ``timestamp without time zone``;
``json`` is ``jsonb``; binary types are ``bytea``; and an ``AUTO_INCREMENT`` column is
an identity column that keeps the copied ids and restarts past MySQL's counter and the
largest id. The dump, both loads and the MySQL digests
run their sessions in UTC: a ``datetime`` is written and read as stored, which the web
application stores in UTC, and a ``timestamp`` as its UTC value. The PostgreSQL digest
and MySQL's row-by-row comparison keep the server's time zone, which changes neither
result: PostgreSQL returns a zoned value as an instant, which the digest reads as UTC,
and the comparison compares each ``timestamp`` with its reload's on the server itself,
both in the one session's zone. Every MySQL
key becomes an index; where the text profile classes a column ``upper``, an index on it,
the primary key's included, also gets a twin on ``upper(column)``, so that the
translated sorts and ``LIKE`` patterns can use an index as MySQL's do (in the
application layout, every index on a ``c_upper`` column does instead). Every object is
named by the layout from its table and columns, not by MySQL's key names; the load's
timings, its ``upper_twins`` and the ``sizes`` figures name each index by the MySQL key
it comes from (``PRIMARY`` for the primary key's), so they stay comparable with the
reload's. The load ends with ``VACUUM (FREEZE, ANALYZE)``. A view is copied only when
its ``SELECT`` is plain columns of one table, each under its own name; any other view is
refused by name.

.. _dev_guide_benchmarks_application_layout:

The **application layout** is the schema the web application runs on when it runs on
PostgreSQL: choose it for a copy the application or its golden-response suite is to run
against, and the single-collation forms for measuring what one collation costs. It gives
each column a type by its class, and records each column's class in the load's details
and its completion record:

``mult_id``
    A text column of a mult field (a field whose ``param_info`` form type is ``GROUP``
    or ``MULTIGROUP``), which the application compares with the ids of ``mult``. It
    becomes the integer type ``mult.id`` has in the layout, and the load records the
    type it gave each such column. Every value must be an integer written as its own
    decimal digits, so that the integer prints back as the stored text, and no larger
    than that type holds; the load fails, before it connects to a server, naming each
    column and how many values are not, or naming each column holding a larger one.
``c_upper``
    Any other text column whose MySQL character set is ASCII, and every string-search
    column (``param_info`` form type ``STRING``) whatever its character set. It gets
    collation ``"C"``, so that ``ILIKE`` and regular expressions run on it, and every
    index on it gets a twin on ``upper(column)``, named with ``__upper``, so that
    ``upper(column) = upper(value)``, ``ORDER BY upper(column), column`` and a prefix
    pattern on ``upper(column)`` use an index.
``icu_level1``
    Every other text column. It gets a nondeterministic ICU collation of locale
    ``und-u-ks-level1``, which the load creates in the copy's schema as
    ``case_accent_insensitive``. While every value is ASCII it compares, groups and
    sorts as MySQL's case- and accent-insensitive collations do, so that an equality
    finds a stored value whatever its case; outside ASCII the two can differ, so the
    load refuses such a value (below). Its MySQL collation must be
    ``utf8mb4_0900_ai_ci``, which ignores case and accents and counts a trailing space as
    the ICU collation does; the load refuses any other, naming the table, column and
    collation, before it reaches a server.
``timestamptz``
    Every ``datetime`` and ``timestamp`` column. It becomes ``timestamp with time
    zone``, the value read as UTC, which the application reads back as an aware time,
    as it does from MySQL.

Every other column keeps the type the type map gives it, and no index other than a
B-tree is built. The load learns which columns are string-search and mult fields from
the dump's own ``param_info`` rows, the table the application reads to decide how a
field is searched, reading each form type as the application does (a ``%`` format or a
``:`` unit after the type leaves the type as it is), so it needs no server and describes
the import that was dumped. A field of a view is the column of that name in the table
the view reads. A field the dump cannot place fails the load, naming the field, but for
one case: a mult field whose category names no table or view has no column of its own,
and the load records it among ``unstored_mult_fields``.

Both text classes reproduce MySQL's comparisons only while every value is ASCII:
``upper()`` under ``"C"`` folds ASCII letters alone, and the ICU collation's equality
and order can differ from MySQL's outside ASCII. A ``c_upper`` value must also not end
in a space, which MySQL's ASCII collation ignores and ``"C"`` does not; MySQL's
``utf8mb4`` collations compare a trailing space, as ICU does, so an ``icu_level1`` value
may end in one. After the rows are in and before any index is built, the load counts
the values of each text column that break its class's condition, and fails naming the
class, table and column and how many values do, leaving no completion record;
``verify`` counts them again on the copy it finds. Neither changes a value.

.. _dev_guide_benchmarks_load_logging:

The two loads do not write the same log. MySQL's ``LOAD DATA`` writes every row to
InnoDB's redo log, and MySQL writes no redo for a sorted index build, ending it with a
checkpoint instead. PostgreSQL's load, under the server's ``wal_level = minimal``,
creates and fills each table in one transaction, so its rows skip the WAL and are
synced to disk at the commit; each index, built in a transaction of its own, skips the
WAL the same way unless it is smaller than ``wal_skip_threshold``. With
``--logged-rows`` each table is created and committed before its rows are copied, so
every row is written to the WAL as MySQL's are, and the session's ``wal_skip_threshold``
is raised to its largest value, so every index is written to the WAL as its build
commits.

Each load's last step leaves a **completion record** in the copy, the JSON of what it
loaded: on PostgreSQL the comment on the copy's schema, on MySQL a one-row view,
``brand_copy_load``, in the reload schema. A load that stops part way leaves none,
and ``verify`` fails such a copy. Each load also deletes the verification records of the
copies it changes before it changes them (a MySQL reload all of them, a PostgreSQL load
its database's), and ``verify`` deletes its own before it starts. A probe session reads
a copy through ``read_verified_copy`` in ``benchmarks/brand_copy``, which connects to
no server and refuses, with
the command to run, a database never verified, one whose verification found a
difference or names no server, and one whose dump or text profile has changed since.
The record names the data directory of the PostgreSQL server the copy was verified on
and the completion records of the copies it read; before it times anything, the session
refuses a PostgreSQL server other than that one, and a copy it reads (the PostgreSQL
copy, or the MySQL reload) whose completion record is not the one verified, as when it
has been loaded again from another dump since.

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

.. _dev_guide_benchmarks_pg_compare:

Comparing two PostgreSQL schemas
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``python -m benchmarks.pg_compare DATABASE:SCHEMA DATABASE:SCHEMA`` compares two schemas
of the harness's PostgreSQL server (``--server-file`` names another) and prints every
difference between them, exiting 1 when there is one, 0 when there is none and 2 when
the comparison could not be made or its report could not be written. The two may be in
one database or in two databases of the server: each is read on a connection of its own
and reduced on the server to the figures compared, so nothing is read across them, and
two servers are not compared, since one would have to read the other's rows. The command
needs the server running, holds its lock while it reads, so no harness load or import
changes either schema meanwhile, and changes nothing. ``--structure-only`` leaves the
rows out, and ``--report FILE`` writes both schemas' snapshots, the differences and the
classes below as JSON.

It compares:

- the schema's owner and privileges;
- the tables, plain and partitioned, the views and the sequences, by name, each with its
  owner and privileges;
- each table's persistence, storage parameters (its TOAST table's among them), access
  method, tablespace, replica identity, row security and whether it is forced, the type
  it is of, the tables it inherits from, its partition key and its partition bound;
- each relation's columns in order, each with its type, collation, nullability, default
  (a generated column's expression, ``STORED`` or ``VIRTUAL``), identity and the name of
  the identity's sequence, statistics target, storage, compression, options and
  privileges, and whether it is the table's own and from how many parents it comes;
- each table's indexes by name -- the primary key's, the unique ones, the ``upper()``
  twins -- by definition, uniqueness, validity, tablespace, clustering, use as the
  replica identity and per-column statistics targets;
- each table's constraints by name, by definition, validation, deferral, ``NO INHERIT``,
  inheritance and enforcement, and its NOT NULL constraints by column, as below;
- each table's triggers with whether each is enabled, its rules, its row security
  policies and its extended statistics objects, and each view's triggers and rules;
- each view's definition and options, such as ``security_invoker``;
- the enum types with their labels in order, the collations the schema defines, and each
  sequence's type, start, increment, bounds, cycling, cache, persistence, owning column
  and next value, the value its next draw gives (a cycling sequence's past its bound is
  the other bound);
- the comment and the security label on the schema and on every object in it, the
  schema's own comment left out where it is a copy's completion record, as below;
- every other object of the schema or of something in it, by its kind and identity,
  with its definition and, where the catalog keeps them, its owner and privileges: other
  types, domains and their constraints, functions, procedures, aggregates, operators and
  their classes and families, conversions, text-search objects, extensions, materialized
  views, foreign tables, casts and transforms of the schema's types, default privileges
  in the schema, and the publications that publish the schema, one of its tables, or
  every table or sequence. Such an object on one side alone is a difference.

It does not compare what the server gathers or derives rather than what the schema is
made of: planner statistics, dependency records, a relation's size and physical
counters, and the ``pg_attver`` attribute option the server stamps on each column. Nor
does it compare what belongs to the database or the server rather than to the schema:
roles, other schemas, languages, access methods, foreign servers, subscriptions, event
triggers, and a publication's own settings beyond what it publishes.

Each definition is the server's own text read with the schema alone on the search path
and the schema's own qualification taken out, so two schemas of different names that
hold the same objects read the same. What is taken out is every identifier spelled as
the schema's name and followed by a dot, whatever it names: a table or an alias named as
one of the two schemas loses its qualification in that schema alone, and the two then
read apart. A string literal, a quoted identifier and a dollar-quoted body keep their
text, so a literal naming either schema is compared as written. The rows are compared
per table by their count, a digest of the rows and, per column, the count of NULLs and a
digest of the values. Each value is
rendered as text by its type, so that two values render alike exactly when the type's
own equality holds between them, but for the floating-point types and ``json``: an
integer as its digits; a ``real`` widened to ``double precision`` and, like a ``double
precision``, as the hexadecimal of its eight bytes, so every bit counts and a negative
zero is not a zero; a ``numeric`` without trailing zeros; text and an enum's label as
themselves, a ``character(n)`` without the trailing spaces its type ignores; ``bytea`` as
hexadecimal; a time with a zone as its UTC time to the microsecond, one without as
stored, a date as ``YYYY-MM-DD``, each with its era (``AD`` or ``BC``), and an infinite
one as ``infinity`` or ``-infinity``; ``jsonb`` written again with each object's keys
sorted and each number by its value, as ``jsonb`` equality takes ``1`` and ``1.0`` to be
one number; ``json``, which has no equality, as its text; a ``boolean`` as ``true`` or
``false``. A column of any other type -- an array, an ``interval``, a ``time`` -- stops
the comparison. A row's rendering marks each NULL apart from any text. Each digest is a sum of
MD5 digests, so the order rows are read in does not count, and everything is read in one
repeatable-read transaction per schema.

What a copy of a MySQL import and a direct PostgreSQL import are expected to differ in is
left out or compared by a rule of its own, and the report lists what each class did:

``django_tables``
    The tables Django's migrations create (``auth_*``, ``django_*``) are left out: a copy
    carries MySQL's as the copy's type map gives them, a direct import has them as
    Django's PostgreSQL backend creates them, and the golden suite on the direct import is
    their test.
``identity_restart``
    An identity's next value is compared as at least one past the largest id its column
    holds, on each side, rather than by equality: a copy restarts it past MySQL's
    ``AUTO_INCREMENT`` counter, which rows carrying their own ids advanced, and the import
    restarts it past the largest id it wrote. The rule applies where the sequence is an
    identity column's on both sides; every other sequence, one a ``serial`` column owns
    among them, is compared whole.
``not_null_names``
    The NOT NULL constraints PostgreSQL 18 and later record are compared by the column
    each is of, with everything the catalog holds of them but their names -- definition,
    validity, ``NO INHERIT``, inheritance and enforcement: the server names each after
    the table it was created under, which for a table the import swapped in is its
    temporary name.
``run_facts``
    The columns that record the run rather than the holdings -- when a bundle or a
    process started, finished or last reported, a process's operating-system id and its
    log's path -- are left out of the rows.
``unordered_lists``
    The ``viewables`` list of ``obs_preview.preview_images`` is digested with its entries
    sorted, so that an entry changed, missing or repeated is a difference and their order
    is not: the import takes the list from ``PdsViewSet.to_dict`` of the ``pdsfile``
    package, which lists a set, in an order that differs from one process to another on
    either brand. No other JSON list is so compared.
``copy_record``
    The schema's own comment is left out on a side where it is the completion record
    ``brand_copy`` writes on the schema it made, recognized by the reader ``brand_copy``
    itself reads the record back with. The record says how and when that schema was
    made, not what the import derived from the holdings, and two copies made at
    different moments differ in it. A schema comment that is not such a record is
    compared on either side, against no comment or another comment, and every comment
    on what is in the schema is compared. The report names each side that held a
    record.

Any other difference in what is compared is a difference, and the command fails on it.

.. _dev_guide_benchmarks_import_acceptance:

An import on both brands
~~~~~~~~~~~~~~~~~~~~~~~~

A direct PostgreSQL import is accepted against the copy of a MySQL import of the same
holdings, on the same commit, when the comparer finds no difference outside the classes
above and the golden suite (``pytest integration_tests``) passes alike on both. At test
scale, with both servers stopped and a database for each created on the PostgreSQL
server:

1. Import on MySQL, then dump the schema, load the dump into the first database in the
   application layout and verify it
   (:ref:`the application layout <dev_guide_benchmarks_application_layout>`)::

       python -m benchmarks.bench_import --scale test --side after --pr <tag> \
           --session m1 --python venv/bin/python --repo-root . --runs 1

2. Import directly into the second database, with MySQL stopped::

       python -m benchmarks.bench_import --scale test --side after --pr <tag> \
           --session p1 --python venv/bin/python --repo-root . --runs 1 \
           --brand postgresql --database <second database> --server-file <server file>

3. Compare the two::

       python -m benchmarks.pg_compare --server-file <server file> \
           <first database>:bench_test_after_m1_1 <second database>:bench_test_after_p1_1

4. Run the golden suite against each, its configuration naming the database and schema.

At complete scale the same is one command, given the complete MySQL import's copy in the
first database and a server file whose budget is MySQL's::

    python -m benchmarks.bench_import --scale complete --side after --pr <tag> \
        --session p1 --python venv/bin/python --repo-root . --runs 1 \
        --brand postgresql --database <second database> --server-file <server file> \
        --import-key workers=<workers> \
    && python -m benchmarks.pg_compare --server-file <server file> \
        --report <report file> \
        <first database>:<copied schema> <second database>:bench_complete_after_p1_1

The idle rule
-------------

The measuring machine runs other work, so before any measured session check that it is
idle -- its load average and its process list -- and have its owner confirm that nothing
will be started until told; tell them when the session ends. The load average each run
records is how a reader checks afterwards.
