.. _user_guide_database_server:

Configuring the Database Server
===============================

OPUS runs against a MySQL or PostgreSQL server with nothing but the account and the
database :ref:`user_guide_installation_database` describes, but a server left at its
defaults imports slowly and searches from disk. This chapter describes, for each brand,
the memory that decides how a search performs and how to size it from the database you
have, the settings that matter to OPUS and what each one does for it, how a statement's
time is limited, how the planner's statistics are kept current, and how to tell whether
the indexes the database carries are the ones its traffic reads.

One server can import and serve at once, or the import can run on one server and the
database be copied to another that serves it, which the deploy chain's ``database/``
scripts do (:ref:`user_guide_deployment`).
Each setting below says which of those it is for. MySQL reads its settings from the
``[mysqld]`` section of the server's option file, and PostgreSQL from
``postgresql.conf`` (``SHOW config_file`` names it). Those marked **startup only** take
effect when the server restarts. On MySQL every other one can also be changed while the
server runs, with ``SET PERSIST``, which keeps the value across restarts; on PostgreSQL
every other one takes effect when the server rereads its configuration, which
``SELECT pg_reload_conf()`` or ``sudo systemctl reload postgresql`` asks for, and
``ALTER SYSTEM SET`` writes a value the server reads beside ``postgresql.conf``.

.. _user_guide_database_server_memory:

Memory
------

The memory a server caches table and index pages in is what decides how a search
performs. A page that is not in memory is read from disk while the request waits, and a
search is a scan of the observation tables or of their indexes, so a server that holds
them in memory answers from memory and one that does not answers at the speed of the
disk.

**Size it from the database you have, not from a rule of thumb.** Each brand's query
below gives the size of each table of an imported database, data and indexes together.
The figures to read from it are these:

* **The total** is the most the cache ever needs. A cache that size holds the whole
  database, and nothing a request reads ever comes from disk once it has been read once.
* **The total less** ``obs_files`` **and** ``obs_preview`` is the least the cache should
  hold. ``obs_files`` lists every file of every observation and is usually the largest
  table by far, and ``obs_preview`` holds the preview image descriptions, but both are
  read one observation, or one page of results, at a time, by primary key, so a request
  reads a few of their pages however large they are. The other observation tables are
  the ones a search scans.

The database grows with every bundle the holdings gain, so run the query again after a
full import, not only when the server is first set up.

.. _user_guide_database_server_memory_mysql:

MySQL: the buffer pool
~~~~~~~~~~~~~~~~~~~~~~

``innodb_buffer_pool_size`` is the setting that decides how a search performs. InnoDB
reads every row and index page through the buffer pool, and with ``innodb_flush_method``
at ``O_DIRECT`` (:ref:`below <user_guide_database_server_settings_mysql>`) the pool is
the one cache of them. The size of each table, data and indexes together, is::

    SELECT table_name,
           ROUND((data_length + index_length) / 1024 / 1024) AS mib
      FROM information_schema.TABLES
     WHERE table_schema = 'opus'
     ORDER BY mib DESC;

with the database's name in place of ``opus``; ``ANALYZE TABLE`` on a table first brings
its figures up to date. A pool of the total holds the whole database; a pool of the total
less ``obs_files`` and ``obs_preview`` holds what a search scans.

Leave room beside the pool for the operating system, for MySQL's per-connection memory,
and, where they share the machine, for the web workers and memcached. On a server that
imports, the pool also bounds the import's index builds: finalization gives its
concurrent index sorts a quarter of the pool between them
(:ref:`dev_guide_import_steps_create_indexes`), so a larger pool builds indexes with
fewer merge passes.

.. _user_guide_database_server_memory_postgresql:

PostgreSQL: shared buffers and the page cache
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``shared_buffers`` is PostgreSQL's own cache of table and index pages. PostgreSQL reads
its data files through the operating system's page cache, so a page can be in either
cache, or in both, and a search answers from memory when what it scans is in one or the
other. The size of each table, data and indexes together, is::

    SELECT c.relname AS table_name,
           ROUND(pg_total_relation_size(c.oid) / 1024.0 / 1024) AS mib
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'opus'
       AND c.relkind = 'r'
     ORDER BY mib DESC;

run in the database ``OPUS_DB_DATABASE`` names, with the schema's name in place of
``opus``. ``pg_total_relation_size`` reads the size of the table's files as they are, its
indexes and its out-of-line values included, so no ``ANALYZE`` is needed first.

PostgreSQL's documentation gives the starting value for ``shared_buffers``: on a server
dedicated to the database with 1 GiB of memory or more, a quarter of the machine's
memory, and it adds that more than 40% is unlikely to work better, because PostgreSQL
relies on the page cache as well. The page cache takes what memory the operating
system, PostgreSQL's connections and, where they share the machine, the web workers and
memcached leave. So the figures above are figures for the two caches together. A page
in the shared buffers can be in the page cache too, so count the shared buffers
beside them: a machine whose memory, less what those others take, is the shared
buffers plus the total keeps the whole database in memory, and one with the shared
buffers plus the total less ``obs_files`` and ``obs_preview`` keeps what a search
scans.
``effective_cache_size`` tells the planner how much the two caches hold
(:ref:`below <user_guide_database_server_settings_postgresql>`).

On a server that imports, the index builds sort in memory of their own, outside the
shared buffers: each build takes up to ``maintenance_work_mem``, and finalization runs
one build on each of ``[import] index_workers`` connections at once
(:ref:`dev_guide_import_steps_create_indexes`), so leave room for that many beside the
shared buffers while it runs.

.. _user_guide_database_server_settings:

The settings, and what each does for OPUS
-----------------------------------------

"Set it to" is the value to start from; the column after it says what the setting does
and when to choose otherwise. "Import" and "serve" name the server the value is for; a
server that does both takes the import value except where a row says so.

.. _user_guide_database_server_settings_mysql:

MySQL's settings
~~~~~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 22 8 22 48

   * - Setting
     - For
     - Set it to
     - What it does for OPUS
   * - ``innodb_buffer_pool_size``
     - both
     - The total from the query above, if the machine has the memory; otherwise no less
       than the total less ``obs_files`` and ``obs_preview``, if it has that
     - The memory InnoDB caches table and index pages in. Sized from the database, as
       above. A machine that cannot hold even the lesser figure beside the operating
       system, the connections and its other processes gets what is left after them, and
       its searches then read part of the observation tables from disk.
   * - ``innodb_buffer_pool_instances``
     - both
     - The default
     - **Startup only.** How many parts the buffer pool is divided into. Each part has its
       own lock and its own list of pages to evict, so threads reading pages at once,
       such as the web workers' searches, wait less for one another. A pool under 1 GiB
       is always one part. Above that, MySQL 8.0's default is 8 parts, and 8.4's is the
       lesser of the pool size divided by twice ``innodb_buffer_pool_chunk_size`` and a
       quarter of the machine's logical CPUs, from 1 to 64. Either suits an OPUS server:
       a machine with few CPUs runs few threads to contend. MySQL rounds the pool size up to a multiple of ``innodb_buffer_pool_chunk_size``
       (128 MiB by default) times the parts, so a pool can come out a little larger than
       asked. The benchmark harness uses one part, so that each of its cold starts is the
       same state (:ref:`dev_guide_benchmarks`); a server has no such need.
   * - ``innodb_redo_log_capacity`` (MySQL 8.0.30 and later)
     - import
     - Import: 4 GiB or more. Serve only: the default, 100 MiB
     - The size of the redo log. The default, 100 MiB, is small beside the gigabytes an
       import writes, and when the log fills, the server holds writes back while it
       flushes pages to make room; a larger log lets it absorb more of an import before
       it must. Before 8.0.30 the same is
       ``innodb_log_file_size`` times ``innodb_log_files_in_group``, startup only.
   * - ``innodb_flush_method``
     - both
     - ``O_DIRECT``
     - **Startup only.** ``O_DIRECT`` reads and writes data files without passing them
       through the operating system's page cache, so the buffer pool is the one copy of
       each page in memory rather than one of two. Use it on a server whose pool is sized
       as above.
   * - ``innodb_flush_log_at_trx_commit``
     - import
     - Import only: ``2``. A server that also serves: the default, ``1``
     - ``2`` writes the redo log at each commit but flushes it to disk once a second,
       rather than at every commit. A crash of the machine can then lose the last second
       of commits, which costs an import server nothing that running the import again
       does not restore. A server that also holds the sessions and carts of a live site
       keeps the default, ``1``.
   * - ``local_infile``
     - import
     - ``ON``, unless the server is shared with clients you do not trust
     - ``ON`` lets the import write its observation rows with ``LOAD DATA LOCAL INFILE``
       from a scratch file, much faster than ``INSERT`` statements. An import whose
       account may change it turns it on itself; otherwise it writes ``INSERT``
       statements, and its log says so and names the statement an administrator can run.
       The files are read from the computer running the import, not from the server's
       disk. The setting is the server's, for every client: any client that also enables
       local loading on its own connection, as the import does, may then load files from
       its own computer. To keep it off on a server shared with clients you do not trust,
       set ``[import] bulk_load = false`` (:ref:`user_guide_installation_configuring`), or
       give the import's account no privilege to change global settings, since an import
       that may turn it on does so; the import then writes ``INSERT`` statements.
   * - ``log_bin``
     - import
     - Off (``skip-log-bin``), unless the server is a replication source or keeps the log
       for point-in-time recovery
     - **Startup only.** ``skip-log-bin`` in the option file turns the binary log off. An
       import's rows would otherwise be written twice, once to the tables and once to
       the binary log, which a server that is not a replication source has no use for.
       A server that also holds a live site's sessions and carts, and restores them to a
       point in time from its binary log, keeps the log on. Where the log is kept, an
       account granted ``SESSION_VARIABLES_ADMIN`` lets the import leave its own writes
       out of it, since running the import again restores them. (``log_bin = OFF`` does not turn it off: it
       names a log file ``OFF``.)
   * - ``innodb_ddl_threads`` (MySQL 8.0.27 and later)
     - import
     - The default, 4
     - The threads the server sorts one index build with. Finalization builds the
       indexes after the rows are loaded, several tables at once when ``[import]
       index_workers`` asks for more than one (:ref:`user_guide_installation_configuring`),
       and the threads of every build running at once compete for the server's cores, so
       the default, 4, suits a server that builds on several tables at once.
   * - ``innodb_ddl_buffer_size`` (MySQL 8.0.27 and later)
     - import
     - The default, 1 MiB
     - The sort memory of one index build. The import sets it for each of its own builds
       from the build's estimated size and the buffer pool (above), so the server's value
       matters only as the least each build gets.
   * - ``innodb_io_capacity``, ``innodb_io_capacity_max``
     - import
     - What a disk benchmark measures the device sustaining, and twice that; 1000 and
       2000 on an SSD until it is measured
     - How many pages a second InnoDB's background flushing writes, normally and at
       most. The defaults, 200 and 2000, suit a spinning disk; an import writes faster
       than a server flushing at 200 pages a second keeps up with, and then waits for
       free pages. Set them from what the data directory's device sustains, measured
       with a disk benchmark, not from the device's rating.
   * - ``innodb_parallel_read_threads``
     - import
     - The default, 4
     - The threads the server reads one clustered index with in parallel. For a query it
       speeds only a ``COUNT(*)`` of a whole table with no ``WHERE`` clause, and ``CHECK
       TABLE``; no search OPUS makes is either. From MySQL 8.0.27 it is also how many
       threads scan a table's rows for an index build, beside ``innodb_ddl_threads``,
       which sort them, so on a server that imports it bounds finalization's index builds
       too: the threads of every build running at once compete for the server's cores, as
       those of ``innodb_ddl_threads`` do.
   * - ``max_connections``
     - serve
     - Every web host's workers times threads, plus the import's connections and the
       administrators', when that is more than the default, 151
     - Each web worker thread keeps its database connection open between requests
       (``[django] conn_max_age``), so a web host holds as many connections as it has
       request slots, workers times threads (:ref:`user_guide_web_server`). Allow for
       every web host's slots, the import's connections (a few for each ``opus_import``
       process, and one more for each of ``[import] index_workers`` during
       finalization), and the administrators'. A server that runs out refuses the
       request that would have opened one more.
   * - ``performance_schema_max_digest_length`` and ``max_digest_length``
     - serve
     - 4096 for both
     - **Startup only.** How much of each statement the server keeps when it counts
       statements by shape (:ref:`user_guide_database_server_statistics`). At the default,
       1024 bytes, OPUS's wide search statements are cut off before the parts that tell
       them apart and are counted as one; 4096 keeps them distinct. The first is capped
       by the second, so raise both.
   * - ``performance_schema_digests_size``
     - serve
     - The default, raised while the overflow row counts many statements
     - **Startup only.** How many statement shapes the server counts. Once the table is
       full, every further shape is counted in one overflow row, so the counts describe
       the traffic only while that row holds few statements
       (:ref:`user_guide_database_server_statistics`).
   * - ``innodb_ft_enable_stopword``, ``ngram_token_size``
     - neither
     - The defaults
     - These shape full-text indexes, and OPUS creates none: its autocomplete matches
       with ``LIKE``. Leave them at their defaults; ``ngram_token_size`` is startup
       only.

.. _user_guide_database_server_settings_postgresql:

PostgreSQL's settings
~~~~~~~~~~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 22 8 22 48

   * - Setting
     - For
     - Set it to
     - What it does for OPUS
   * - ``shared_buffers``
     - both
     - A quarter of the machine's memory, on a server dedicated to the database with
       1 GiB or more
     - **Startup only.** The memory PostgreSQL caches table and index pages in, beside
       the operating system's page cache, which holds them as well (above). The quarter
       is the starting value PostgreSQL's documentation gives; it adds that more than
       40% is unlikely to work better. The default is 128 MiB.
   * - ``effective_cache_size``
     - both
     - The shared buffers and the page cache PostgreSQL's files can have together: the
       machine's memory less the operating system, the connections and its other
       processes
     - The planner's estimate of the cache a statement has, which it weighs when it
       chooses between reading an index and scanning a table: a higher value makes an
       index scan more likely. It allocates nothing. The default is 4 GiB.
   * - ``max_wal_size``
     - import
     - Import: ``4GB`` to start, raised while the server's log still warns that
       checkpoints come too often. Serve only: the default, 1 GiB
     - How far the write-ahead log may grow between automatic checkpoints. An import
       writes far more than 1 GiB, and each checkpoint it fills the log to flushes every
       changed page to disk; a larger log means fewer of them. The server writes a
       message to its log when checkpoints caused by a full log come closer together
       than ``checkpoint_warning``, 30 seconds by default, which says the setting ought
       to be raised. A larger ``shared_buffers`` usually wants a larger one too. The
       cost is disk: the write-ahead log may grow to about this size.
   * - ``synchronous_commit``
     - import
     - Import only: ``off``. A server that also serves: the default, ``on``
     - ``off`` returns from a commit before its write-ahead log is flushed to disk. A
       crash can then lose the last commits, though it corrupts nothing, which costs an
       import server nothing that running the import again does not restore. A server
       that also holds the sessions and carts of a live site keeps the default, ``on``.
   * - ``wal_level``, ``max_wal_senders``
     - import
     - ``minimal`` and ``0``, unless the server is a replication source or archives its
       log for point-in-time recovery
     - **Startup only.** The default level, ``replica``, writes enough to the log for
       archiving and replication, which a server that is neither a replication source
       nor archiving has no use for; ``minimal`` writes only what recovery from a crash
       needs, and some statements that change a table or index created or emptied in
       the same transaction write none. The server does not start with ``minimal`` and
       any WAL sender, so ``max_wal_senders``, 10 by default, goes to 0 with it, and
       ``archive_mode`` stays off. A server that also holds a live site's sessions and
       carts, and restores them to a point in time from its archived log, keeps
       ``replica``.
   * - ``maintenance_work_mem``
     - import
     - Larger than the default, 64 MiB, as far as ``[import] index_workers`` builds at
       once leave room beside the shared buffers
     - The sort memory of one index build and of one foreign key's addition, which
       finalization runs after the rows are loaded. The import leaves it at the server's
       setting, and PostgreSQL's documentation names raising it as a way to load large
       amounts of data faster, and as one that may speed restoring a dump, which is how
       ``load_db.sh`` loads a copy. Each connection builds one index at a time, so
       finalization takes up to ``index_workers`` times this at once, and each autovacuum
       worker may take as much again. A build that uses parallel workers shares one
       build's limit among them.
   * - ``max_parallel_maintenance_workers``
     - import
     - The default, 2
     - The worker processes one B-tree index build may start beside its own, taken from
       ``max_worker_processes`` and limited by ``max_parallel_workers``. The import does
       not raise it. Finalization builds on several tables at once when ``[import]
       index_workers`` asks for more than one (:ref:`user_guide_installation_configuring`),
       and the workers of every build running at once compete for the server's cores, so
       the default, 2, suits a server that builds on several tables at once.
   * - ``max_connections``
     - serve
     - Every web host's workers times threads, plus the import's connections, the
       administrators' and the superusers' reserve, when that is more than the default,
       100
     - **Startup only.** Each web worker thread keeps its database connection open
       between requests (``[django] conn_max_age``), so a web host holds as many
       connections as it has request slots, workers times threads
       (:ref:`user_guide_web_server`). Allow for every web host's slots, the import's
       connections (a few for each ``opus_import`` process, and one more for each of
       ``[import] index_workers`` during finalization), and the administrators'. The
       last ``superuser_reserved_connections`` of them, 3 by default, are kept for
       superusers. A server that runs out refuses the request that would have opened one
       more.
   * - ``statement_timeout``
     - serve
     - Optional; set on the account OPUS connects as, not here: :ref:`below
       <user_guide_database_server_time_limit>`
     - How long one statement may run before the server ends it. PostgreSQL's
       documentation advises against setting it in ``postgresql.conf``, where it holds
       every session; set on the account, it holds the sessions of the account OPUS
       connects as, from which the import and the copy to a second server exempt
       themselves.
   * - ``shared_preload_libraries``, ``pg_stat_statements.max``
     - serve
     - ``pg_stat_statements``; the default, 5000, raised while statements are discarded
     - **Startup only.** ``pg_stat_statements`` counts statements by shape
       (:ref:`user_guide_database_server_statistics`), and has to be loaded as the server
       starts. ``pg_stat_statements.max`` is how many shapes it counts; once it has seen
       more, it discards the least-executed, so the counts describe the traffic only
       while it discards few.

.. _user_guide_database_server_time_limit:

Limiting how long a statement runs
----------------------------------

**OPUS limits the autocomplete's statements itself**, to half a second each: on MySQL a
statement carries a ``MAX_EXECUTION_TIME`` hint, and on PostgreSQL its transaction sets
``statement_timeout`` with ``SET LOCAL``. Either way, one that runs out of time is
stopped, and the autocomplete falls back to a quicker statement over every stored value,
or offers no choices when that one runs out of time too.

**A search's regular expression is bounded on each brand.** On MySQL each match stops
at ``regexp_time_limit``, a count of the match engine's steps, and fails the search;
leave it at its default. On PostgreSQL a match runs for as long as the pattern takes,
and compiling a pattern can itself take long, so OPUS limits the statements that carry
one, to 30 seconds each (``SEARCH_REGEX_TIME_LIMIT`` in the application's settings):
the statement that stores the results of a search holding a regular expression, and the
server's check that the pattern compiles, each run under a ``statement_timeout`` set
with ``SET LOCAL`` for that statement alone. A search that runs out of time is answered
as any search whose results could not be stored, and is stored by the next request for
it that finishes in time; a pattern the server cannot compile in time is refused as an
invalid one.

**A statement timeout on the account is optional.** Giving the account the web
application connects as one limits every statement the application does not limit
itself::

    ALTER ROLE <user> SET statement_timeout = '<duration>';

The duration is the service's to choose. It has to exceed the longest request the
service means to answer, and storing a large search's results is the longest statement
the application sends. For the statements OPUS limits itself, its own ``SET LOCAL``
takes the account's place. The import and the copy to a second server are not held to
it: :ref:`user_guide_installation_postgresql` says how each sets its own.

.. _user_guide_database_server_planner_statistics:

Refreshing the planner's statistics
-----------------------------------

The planner chooses how to run a statement from statistics the server keeps about each
table's rows and keys, and ``ANALYZE TABLE`` on MySQL, ``ANALYZE`` on PostgreSQL,
refreshes them. Where OPUS's own writes change them, they are refreshed this way:

* **After an import.** ``opus_import --analyze-tables``, the last step of every
  finalization, refreshes them for every observation and mult table: on MySQL with
  ``ANALYZE TABLE``, and on PostgreSQL with ``VACUUM (ANALYZE)``, whose vacuum marks the
  table's pages all-visible, so that a search the server can answer from an index alone
  reads only the index, without waiting for autovacuum to reach the table.
* **After a copy is loaded on a second server.** On MySQL InnoDB recalculates a table's
  statistics in the background once more than a tenth of its rows have changed
  (``innodb_stats_auto_recalc``, on by default), and ``ANALYZE TABLE`` on each of the
  copy's tables recalculates them at once. On PostgreSQL a dump carries no statistics,
  and ``load_db.sh`` gathers them for every table it loaded
  (:ref:`copying a database <user_guide_deployment_postgresql_copy>`).
* **While the site serves.** On MySQL nothing is refreshed: InnoDB asks the index how
  many rows a key's value has as it plans a statement, so a search's results just stored
  are counted. On PostgreSQL the planner reads what ``ANALYZE`` last sampled, so after
  it stores the results of a large search the application has PostgreSQL analyze
  ``search_results.search_id``, which only the table's owner, the database's owner
  or a superuser may do (:ref:`user_guide_installation_postgresql`); and the
  autovacuum daemon, on by default, analyzes any table whose content has changed
  enough.

To refresh them by hand, run ``ANALYZE TABLE <table>`` on MySQL or ``ANALYZE <table>``
on PostgreSQL, or ``opus_import --analyze-tables`` with ``OPUS_CONFIG`` naming the
installation whose database it is.

.. _user_guide_database_server_statistics:

Which indexes the traffic reads
-------------------------------

Every index costs disk, cache and import time, and earns its place only if a search
reads it. The way to tell is the server's own counters, read after it has served the
site's traffic for long enough to have seen the searches people make -- a month on the
database being judged. On each brand two queries give what is needed: how often each
index was read, with its size, and which statements took the time.

Reading MySQL's counters
~~~~~~~~~~~~~~~~~~~~~~~~

**How often each index was read**, with its size::

    SELECT u.OBJECT_NAME AS table_name,
           u.INDEX_NAME AS index_name,
           u.COUNT_READ AS reads,
           ROUND(s.stat_value * @@innodb_page_size / 1024 / 1024) AS mib
      FROM performance_schema.table_io_waits_summary_by_index_usage u
      LEFT JOIN mysql.innodb_index_stats s
             ON s.database_name = u.OBJECT_SCHEMA
            AND s.table_name = u.OBJECT_NAME
            AND s.index_name = u.INDEX_NAME
            AND s.stat_name = 'size'
     WHERE u.OBJECT_SCHEMA = 'opus'
     ORDER BY u.OBJECT_NAME, u.COUNT_READ;

A row whose ``index_name`` is ``NULL`` counts the rows its table gave up to scans that
used no index at all, so a table with many such reads is searched by a column with no key.

**Which statements took the time**::

    SELECT COUNT_STAR AS executions,
           ROUND(SUM_TIMER_WAIT / 1e12, 1) AS total_s,
           SUM_ROWS_EXAMINED AS rows_examined,
           SUM_NO_INDEX_USED AS without_index,
           DIGEST_TEXT
      FROM performance_schema.events_statements_summary_by_digest
     WHERE SCHEMA_NAME = 'opus'
     ORDER BY SUM_TIMER_WAIT DESC
     LIMIT 50;

**How to read them:**

* **The window is the server's uptime.** Both tables count from the moment the server
  started (``SHOW GLOBAL STATUS LIKE 'Uptime'`` gives it in seconds), and restarting it
  empties them. A database switched in during the window has been counted only since
  then.
* **The statement counts are complete only when the overflow row is small.** Once the
  server has counted ``performance_schema_digests_size`` shapes, it counts every further
  one in the row whose ``DIGEST`` is ``NULL``::

      SELECT COUNT_STAR FROM performance_schema.events_statements_summary_by_digest
       WHERE DIGEST IS NULL;

  A count there that is large beside the other rows' means the table filled early and
  the list leaves out much of the traffic; raise ``performance_schema_digests_size``
  and collect again.

Reading PostgreSQL's counters
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Run these in the database ``OPUS_DB_DATABASE`` names, with the schema's name in place of
``opus``.

**How often each index was read**, with its size::

    SELECT s.relname AS table_name,
           s.indexrelname AS index_name,
           s.idx_scan AS scans,
           ROUND(pg_relation_size(s.indexrelid) / 1024.0 / 1024) AS mib
      FROM pg_stat_user_indexes s
     WHERE s.schemaname = 'opus'
     ORDER BY s.relname, s.idx_scan;

``scans`` counts the scans begun on the index, not the rows they read. The rows each
table gave up to scans that used no index are counted per table::

    SELECT relname AS table_name,
           seq_scan AS scans,
           seq_tup_read AS rows_read
      FROM pg_stat_user_tables
     WHERE schemaname = 'opus'
     ORDER BY seq_tup_read DESC;

so a table with many such rows is searched by a column with no key.

**Which statements took the time** is counted by the ``pg_stat_statements`` module, which
the server loads as it starts (``shared_preload_libraries``, above) and which is then
added to the database once, as the server's superuser, with ``CREATE EXTENSION
pg_stat_statements``::

    SELECT calls AS executions,
           ROUND((total_exec_time / 1000)::numeric, 1) AS total_s,
           rows,
           query
      FROM pg_stat_statements
     WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
     ORDER BY total_exec_time DESC
     LIMIT 50;

It tells statements apart by the whole of each statement and keeps each one's text
whole, so wide search statements stay distinct with no setting.

**How to read them:**

* **The window is since the counters were last emptied.** They are kept across a clean
  restart, and emptied by a crash or an immediate shutdown and by ``pg_stat_reset()``;
  ``SELECT stats_reset FROM pg_stat_database WHERE datname = current_database()`` gives
  the time of the last reset. A schema switched in during the window has been counted
  only since then.
* **The statement counts cover the whole database**: ``pg_stat_statements`` records the
  database a statement ran in, not the schema, so every OPUS schema in it, the one an
  import is building included, is counted together.
* **The statement counts are complete only while few statements are discarded.** Once
  the module has seen ``pg_stat_statements.max`` shapes, it discards the least-executed
  to make room, and counts how often it has::

      SELECT dealloc, stats_reset FROM pg_stat_statements_info;

  A ``dealloc`` that grows while the site serves means the list leaves out much of the
  traffic; raise ``pg_stat_statements.max`` and collect again.

What to do with the counts
~~~~~~~~~~~~~~~~~~~~~~~~~~

**Keys only an import reads count as zero** in a window with no import in it: the key on
``obs_general``'s bundle column, which the per-bundle delete reads, is one. An import on
the same server during the window counts its own reads beside the site's.

The result is the input for removing plain keys -- a primary or unique key enforces a
rule about the rows, and stays whatever its reads -- by this rule: a plain key goes when
the window shows no read of it, or when it leads a composite key on the same table (the
composite answers every read the shorter key does), **unless** the import, or a part of
the application the traffic in the window did not exercise, reads by it; a foreign key
needs it; its column is one autocomplete searches, whose prefix match reads it; or the
other column of its ``1``/``2`` pair keeps one. A key that leads a composite goes even
then. Keys are declared in the table schemas that ship with each release
(:ref:`dev_guide_table_schemas`), so removing one is a change to a release, which takes
effect at the next full import. A search whose key was removed still answers, by a scan,
which the scans without an index above show. Creating the key again on the served
database restores it until a release declares it again: ``ALTER TABLE ... ADD KEY`` on
MySQL, and on PostgreSQL the ``CREATE INDEX`` statements that ``pg_indexes``'
``indexdef`` column gives for the key's indexes in a schema that still has them.
