.. _dev_guide_import_db:

The Import Database Layer and Shared Helpers
============================================

Two modules sit underneath every step. :mod:`opus_import.importdb` is the only way the
pipeline talks to a database, and :mod:`opus_import.import_util` is where the helpers
the steps and the obs classes share live. Beside them,
:mod:`opus_import.bundle_descriptors` turns the bundles named on the command line into
the bundle ids every step works with.

.. _dev_guide_import_db_importdb:

opus_import.importdb
--------------------

One module or package per database brand, behind one abstract interface.
:func:`opus_import.importdb.get_db` is the only way the pipeline opens a database: it
dispatches on the brand named in the configuration and returns an
:class:`~opus_import.importdb.super.ImportDBSuper`, **so no step module names a brand**.
MySQL and PostgreSQL each implement the whole interface
(:ref:`dev_guide_import_db_mysql`, :ref:`dev_guide_import_db_postgresql`). A step that
writes a query of its own takes each part whose form differs by brand from the database
object (:ref:`dev_guide_import_db_step_queries`).

The package's whole public surface is :func:`~opus_import.importdb.get_db`,
:func:`~opus_import.importdb.lock_name`, which names a lock belonging to one
schema (:meth:`~opus_import.importdb.super.ImportDBSuper.named_lock`), and
:exc:`~opus_import.importdb.errors.ImportDBError`, the exception the layer raises. Its
subclass, :exc:`~opus_import.importdb.errors.RollbackError`, is a failed transaction whose
rollback failed too. A failed database operation always aborts the import, except the
ones :ref:`dev_guide_import_db_transactions` describes as run again or handled by their
caller.

A connection's identity -- the host, the database name, the schema, the user and the
password -- is one frozen :class:`~opus_import.importdb.settings.ConnectionSettings`.
:func:`~opus_import.importdb.get_db` builds it, a brand's constructor takes it, and
:meth:`~opus_import.importdb.connection.ImportDBConnection.open_sibling_connection` hands the same
object to the connection it opens. The password is not part of its ``repr``.

The interface is built in layers, each a module of its own and each the base class of the
next, so that a flow every brand shares is written once and a brand writes only what is
its own: the SQL it renders and the driver it sends it through. Read from the bottom up:

- :class:`~opus_import.importdb.statements.StatementRunner` sends a statement, logs it,
  skips it in a read-only run, and translates its failure
  (:ref:`dev_guide_import_db_statements`).
- :class:`~opus_import.importdb.connection.ImportDBConnection` holds the settings, the
  transaction a body runs in, the Python warnings an operation collects, and the state
  every layer above shares, so that one constructor makes the whole object.
- :class:`~opus_import.importdb.catalog.ImportDBCatalog` owns the schema's tables: the
  caches of their names and columns, and the walk from a table schema to a neutral
  definition (:ref:`dev_guide_import_db_definition`) and the keys a table is created
  with.
- :class:`~opus_import.importdb.rows.ImportDBRows` writes rows in packets and answers for
  the writes a read-only run does not send (:ref:`dev_guide_import_db_read_only`).
- :class:`~opus_import.importdb.bulk_load.ImportDBBulkLoad` loads rows a transaction at a
  time, guarded or not, and falls back to packets (:ref:`dev_guide_import_db_bulk_load`).
- :class:`~opus_import.importdb.index_build.ImportDBIndexBuild` builds keys on several
  tables at once over sibling connections (:ref:`dev_guide_import_db_siblings`).
- :class:`~opus_import.importdb.super.ImportDBSuper` adds the retry of a transaction, the
  named lock, the operations each brand writes whole, and the parts of a step's own
  queries (:ref:`dev_guide_import_db_step_queries`); it is the class the pipeline
  holds.

:mod:`opus_import.importdb.errors` holds the two exceptions, below every layer.

.. mermaid::
    :zoom:

    classDiagram
        class StatementRunner {
            <<abstract>>
            +conn
            +logger
            +read_only
            +log_sql
            #_execute()
            #_run()
            #_statements()
            #_execute_and_fetchall()
            #_run_statement()*
            #_translate_error()*
        }
        class ImportDBConnection {
            <<abstract>>
            +settings
            +bulk_load
            +scratch_dir
            +transaction_rows
            +transaction()
            +failures_expected()
            +open_sibling_connection()
            +foreign_keys_unchecked()
            #_operation()
            +quote_identifier()*
            +close()*
            +socket_descriptor()*
            #_set_foreign_key_checks()*
        }
        class ImportDBCatalog {
            <<abstract>>
            +table_names()
            +forget_table_names()
            +table_exists()
            +table_info()
            +create_table()
            +drop_table()
            +rename_tables_atomically()
            +run_ddl()
            +analyze_table()
            +settle_table()
            #_read_table_names()*
            #_read_columns()*
            #_create_table_statement()*
            #_drop_table_statement()*
            #_rename_tables_statement()*
            #_execute_waiting_for_locks()*
            #_analyze_table_statement()*
            #_settle_table()*
        }
        class ImportDBRows {
            <<abstract>>
            +read_rows()
            +insert_rows()
            +upsert_rows()
            +update_row()
            +conditional_update()
            +increment_counter()
            +repoint_cart()
            #_changed_rows_update()
            #_packet_rows()
            #_insert_packet()*
            #_upsert_packet()*
            #_update_matched_rows()*
            #_update_changed_rows()*
            #_counter_statement()*
            #_advance_counter()*
            #_repoint_cart_statements()*
            #_counted_writes()*
        }
        class ImportDBBulkLoad {
            <<abstract>>
            +bulk_load_path
            +bulk_load_rows()
            #_load_chunk()*
        }
        class ImportDBIndexBuild {
            <<abstract>>
            +build_indexes()
            +add_keys_statements()*
            +add_foreign_key_statement()*
            +add_foreign_keys()*
            +index_space_budget()*
            +read_table_keys()*
        }
        class ImportDBSuper {
            <<abstract>>
            +JOINED_PARENT_ALIAS
            +retrying()
            +named_lock()
            #_wait_for_named_lock()*
            #_free_named_lock()*
            +count_nulls()
            +in_values_condition()
            +the operations a brand writes whole()*
            +the parts of a step's queries()*
        }
        class MySQLQueries {
            <<abstract>>
            the parts of a step's queries
        }
        class ImportDBMySQL {
            +default_engine
            +mysql_version
            implements every abstract member
        }
        class PostgreSQLConnection {
            +server_version
            connection and session
        }
        class PostgreSQLCatalog {
            catalog reads
        }
        class PostgreSQLLocks {
            advisory locks
        }
        class PostgreSQLDDL {
            tables and the view
        }
        class PostgreSQLKeys {
            keys and the next id
        }
        class PostgreSQLWrites {
            inserts, upserts, updates, deletes
        }
        class PostgreSQLReads {
            reads, junctions, row locks
        }
        class PostgreSQLCopyLoad {
            +keeps_foreign_keys_checked
            COPY FROM STDIN
        }
        class PostgreSQLSessions {
            carry-over
        }
        class PostgreSQLQueries {
            the parts of a step's queries
        }
        class ImportDBPostgreSQL {
        }
        class ImportDBError {
            Exception
        }
        class RollbackError {
            ImportDBError
        }

        StatementRunner <|-- ImportDBConnection
        ImportDBConnection <|-- ImportDBCatalog
        ImportDBCatalog <|-- ImportDBRows
        ImportDBRows <|-- ImportDBBulkLoad
        ImportDBBulkLoad <|-- ImportDBIndexBuild
        ImportDBIndexBuild <|-- ImportDBSuper
        ImportDBSuper <|-- MySQLQueries
        MySQLQueries <|-- ImportDBMySQL
        ImportDBSuper <|-- PostgreSQLConnection
        PostgreSQLConnection <|-- PostgreSQLCatalog
        PostgreSQLCatalog <|-- PostgreSQLLocks
        PostgreSQLLocks <|-- PostgreSQLDDL
        PostgreSQLDDL <|-- PostgreSQLKeys
        PostgreSQLKeys <|-- PostgreSQLWrites
        PostgreSQLWrites <|-- PostgreSQLReads
        PostgreSQLReads <|-- PostgreSQLCopyLoad
        PostgreSQLCopyLoad <|-- PostgreSQLSessions
        PostgreSQLSessions <|-- PostgreSQLQueries
        PostgreSQLQueries <|-- ImportDBPostgreSQL
        ImportDBError <|-- RollbackError
        ImportDBMySQL ..> ImportDBError : raises
        ImportDBPostgreSQL ..> ImportDBError : raises

.. _dev_guide_import_db_foreign_key_checks:

Table names and foreign key checks
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Every method takes a table's name as the schema holds it. There is one set of tables,
the one the web application reads, whichever write path an import takes
(:ref:`dev_guide_import_write_paths`), so no method adds a prefix or any other qualifier
to a name, and neither does any step.

:meth:`~opus_import.importdb.connection.ImportDBConnection.foreign_keys_unchecked` is a context
manager that turns the connection's foreign key checks off while its body runs and back
on however the body ends, where the brand can. The brand supplies
``_set_foreign_key_checks(enabled)``. The MySQL brand implements it as ``SET SESSION
foreign_key_checks``, and there each table loads alone, as its own rows fill a
transaction. PostgreSQL has no such switch short of the replication role, which only a
superuser may take, so the PostgreSQL brand's changes nothing and says so in
:attr:`~opus_import.importdb.connection.ImportDBConnection.keeps_foreign_keys_checked`:
there each row is checked as it is written against the foreign keys its table has, and
:class:`~opus_import.steps.do_import_index.TableRowSink` loads the rows waiting for each
table a table's foreign keys reference before it loads that table's, so that a child's
row never reaches the server before its parent's. With the checks off a
write is not checked against the foreign keys and **a delete cascades nothing**, so the
import turns them off for two things only: loading a bundle, whose orphans validation
counts instead (:ref:`dev_guide_import_steps_do_validate`), and adding foreign keys in
finalization, which on MySQL is then an in-place change that does not read the rows
already there
(:meth:`~opus_import.importdb.index_build.ImportDBIndexBuild.add_foreign_keys`). Every delete -- a
bundle's before it is loaded, ``--delete-bundles``, the duplicate step -- runs with the
checks on, so that ``cart``'s cascading foreign key removes the cart rows it would
otherwise orphan.

.. _dev_guide_import_db_keys:

Keys on a fresh import
~~~~~~~~~~~~~~~~~~~~~~

:mod:`opus_import.table_keys` reads a schema's keys as
:class:`~opus_import.table_keys.TableKey` values -- a kind, the columns in order and,
for a foreign key, what it references and what it does on delete -- which compare by
those and never by name, because the server names an unnamed key itself.
:meth:`~opus_import.importdb.catalog.ImportDBCatalog.create_table` always creates a table
whose name begins ``obs_`` or ``mult_``
(:data:`~opus_import.table_keys.KEY_FILTERED_TABLE_PREFIXES`) with **the keep set**,
:func:`~opus_import.table_keys.create_time_keys`, exactly: the primary key, every unique
key, every ``{"constraint": ...}`` entry (rendered raw, as always), and the keys the
per-bundle delete reads: the ``bundle_id`` key of ``obs_general``, the one table it
selects by ``bundle_id`` (:func:`~opus_import.table_keys.is_bundle_keyed_table`), and in
every other observation table a plain key on ``obs_general_id`` alone where the table
declares one. Every other observation table is reached by joining ``obs_general`` on
``obs_general_id``, which leads its primary key -- or, in
``obs_surface_geometry_target``, whose primary key starts with ``target_name``, the
plain key on ``obs_general_id`` it is created with -- and ``obs_pds``'s ``bundle_id``
key waits for finalization like any other plain key. It does so on both write paths, so a table first
created by an append is keyed by the ``--finalize`` that follows, as every table of a
fresh import is. ``mult_field`` and ``mult_group`` declare only a primary key and unique
keys, so the keep set is every key they have. A table of neither kind, ``mult`` among
them, is created with every key its schema declares,
table-level ``foreign_key``, ``primary_key``, ``unique`` and ``key`` entries included
(:ref:`dev_guide_table_schemas`), which is how ``cart`` has its cascading foreign key,
and ``search_results`` its keys over two columns, from the start.

:func:`~opus_import.table_keys.add_secondary_indexes` is the complement over those
tables: the declared keys the keep set leaves out, plain keys first and foreign keys
last, plus a plain key on each foreign-key column no other key leads, so the index each
foreign key needs already exists when the foreign key is added.
Finalization's ``--create-indexes`` adds what it lists
(:ref:`dev_guide_import_steps_create_indexes`). Both read the same column entries, so
the two can never disagree; a unit test checks that they partition the keys of every
schema whose name begins ``obs_`` or ``mult_``, and that the keep set holds every key
the delete reads.

.. _dev_guide_import_db_siblings:

Sibling connections and the index build
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

:meth:`~opus_import.importdb.connection.ImportDBConnection.open_sibling_connection` opens a second
connection to the same schema, configured as the first, **with no logger**: ``_enter`` and ``_exit`` swap the process-wide :func:`warnings.showwarning`,
which is not safe to do from several threads at once, so a sibling reports nothing and
the connection that opened it logs on its behalf.

:meth:`~opus_import.importdb.index_build.ImportDBIndexBuild.build_indexes` runs statements that add
keys, each table's in order on one connection, for **different tables at once** across
up to ``workers`` siblings, one per thread, or one table at a time on the connection
itself when ``serial`` asks for it or there is one worker. Each connection is prepared
first (``_prepare_index_session``), and its sort memory is sized before each statement
for the statement's largest key and the indexes it builds at once
(``_size_index_sort``). Both hooks are the brand's: the MySQL brand sets the session's
sort memory and temporary directory (:ref:`dev_guide_import_db_mysql`), and the
PostgreSQL brand leaves both to the server's settings
(:ref:`dev_guide_import_db_postgresql`). Under a space budget a statement waits until its estimate fits
beside the statements already running, and one larger than the whole budget is refused
before anything runs. A failed statement stops its own table; the other tables finish,
and the failures are raised together as one
:exc:`~opus_import.importdb.errors.ImportDBError` once every table is done. The
parent logs each table's duration as it finishes.

What the layers do, and what a brand supplies
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

:class:`~opus_import.importdb.super.ImportDBSuper` declares the whole database interface.
The operations every brand shares are written once, in the layer that owns them; the
rest are abstract methods (:mod:`abc`) and are what a brand supplies: a brand class that
lacks one cannot be instantiated. The class lists them itself, so this prints them from
the code::

    python -c "from opus_import.importdb.super import ImportDBSuper; print(*sorted(ImportDBSuper.__abstractmethods__), sep='\\n')"

The operations the layers write for every brand, each calling the brand's hooks for what
is its own:

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Operation
     - Contract
   * - :meth:`~opus_import.importdb.catalog.ImportDBCatalog.table_names`\ ``(prefix=None)``
     - The tables in the schema, optionally filtered by one prefix or several, read once
       (``_read_table_names``) and cached. **They are sorted**, because a caller handing
       out row ids while iterating this would otherwise produce a different database on a
       different machine.
   * - :meth:`~opus_import.importdb.catalog.ImportDBCatalog.forget_table_names`\ ``()``
     - Make the next ``table_names`` read the names from the server again, for a table
       another process may have created since a cached read.
   * - :meth:`~opus_import.importdb.catalog.ImportDBCatalog.table_info`\ ``(table_name)``
     - The table's columns as the database currently defines them, in the same shape a
       packaged schema has, read once per table (``_read_columns``) and forgotten
       whenever a definition changes through the connection.
   * - :meth:`~opus_import.importdb.catalog.ImportDBCatalog.create_table`\ ``(table_name, schema, ignore_if_exists=True)``
     - Create a table from an OPUS table schema, with the keys
       :ref:`dev_guide_import_db_keys` describes, from the neutral definition
       (:ref:`dev_guide_import_db_definition`) the brand renders
       (``_create_table_statement``). Returns True if it created one, False if it was
       already there.
   * - :meth:`~opus_import.importdb.catalog.ImportDBCatalog.drop_table`\ ``(table_name, ignore_if_not_exists=True)``
     - Delete a table.
   * - :meth:`~opus_import.importdb.catalog.ImportDBCatalog.rename_tables_atomically`\ ``(renames, *, schemas, lock_wait_timeout_s, attempts)``
     - Rename several tables in one statement that takes effect all at once, for the
       swap (:ref:`dev_guide_import_steps_table_swap`). ``schemas`` gives each renamed
       table's schema by the name it is renamed from, from which a brand that names a
       table's indexes, constraints and other objects after the table renames them with
       it.
   * - :meth:`~opus_import.importdb.catalog.ImportDBCatalog.analyze_table`\ ``(table_name)``
     - Recompute the table's key distribution statistics.
   * - :meth:`~opus_import.importdb.catalog.ImportDBCatalog.settle_table`\ ``(table_name)``
     - Settle a table for reading once the import has finished writing it: its
       statistics, and whatever housekeeping the brand's reads depend on
       (``_settle_table``). The finishing step ``--analyze-tables`` runs it on each
       table it covers. It is refused while a transaction is open on the connection.
   * - :meth:`~opus_import.importdb.catalog.ImportDBCatalog.run_ddl`\ ``(cmd)``
     - Run one statement that changes a table's definition.
   * - :meth:`~opus_import.importdb.rows.ImportDBRows.insert_rows` / :meth:`~opus_import.importdb.rows.ImportDBRows.upsert_rows`
     - Insert many rows, or insert them updating any whose key is already present, in
       packets of :data:`~opus_import.importdb.rows.INSERT_PACKET_ROWS` rows, or fewer
       where the brand's server limits how many parameters one statement binds
       (``_packet_rows``), each one statement of the brand's (``_insert_packet``,
       ``_upsert_packet``). An upsert's rows are grouped by the columns they carry first.
   * - :meth:`~opus_import.importdb.bulk_load.ImportDBBulkLoad.bulk_load_rows`\ ``(table_name, rows, guard=None)``
     - Write many rows by the brand's fast path (``_load_chunk``), at most
       ``transaction_rows`` to a transaction, or as ``insert_rows`` does where the server
       allows nothing faster. The observation rows go through it
       (:ref:`dev_guide_import_db_bulk_load`).
   * - :meth:`~opus_import.importdb.rows.ImportDBRows.update_row`\ ``(table_name, row, where, where_params=None)``
     - Assign new values to the rows a WHERE clause selects, and return how many rows
       the clause matched; 0 in a read-only run.
   * - :meth:`~opus_import.importdb.rows.ImportDBRows.conditional_update`\ ``(table_name, row, where, where_params)``
     - The same, returning how many rows changed: 0 when the clause, the condition the
       change depends on, selected none, and -1 in a read-only run. Every move between
       the bundle registry's states is one.
   * - :meth:`~opus_import.importdb.rows.ImportDBRows.increment_counter`\ ``(table_name, column, key_column, key)``
     - Add one to a counter column of one row and return the new value as this
       connection set it, locking only that row until the transaction ends; raise when
       no row has the key. A read-only run returns the stored value advanced by every
       addition the run has made (``_simulated_count``). ``mult_field.last_id`` is the
       one counter.
   * - :meth:`~opus_import.importdb.rows.ImportDBRows.repoint_cart`\ ``(generation)``
     - Point every ``cart`` row at a generation's observation with the same OPUS ID, or
       delete it when the generation has none, in one transaction; a generation's switch
       and revert. A read-only run moves and deletes nothing.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.named_lock`\ ``(name)``
     - A context manager holding a named lock while its body runs, waiting
       for it first. The lock belongs to the connection, so it survives the body's
       commits; a release that fails after a failed body does not replace the body's
       exception. A read-only run takes no lock.

The abstract members, each brand's own: the operations it writes whole, then the hooks
the layers call. The docstrings in ``src/opus_import/importdb/`` give each full contract.

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Abstract member
     - Contract
   * - :meth:`~opus_import.importdb.connection.ImportDBConnection.quote_identifier`\ ``(s)``
     - Return a name quoted for use as an identifier. The name ``obs_general`` is
       rendered as ``obs_general_rows``, the base table the import reads and writes
       (:ref:`dev_guide_import_generations`), and ``table_names``, ``table_info`` and
       ``read_table_keys`` report that table as ``obs_general``.
   * - :meth:`~opus_import.importdb.catalog.ImportDBCatalog.create_obs_general_view`\ ``(schema)`` / :meth:`~opus_import.importdb.catalog.ImportDBCatalog.drop_obs_general_view`\ ``()``
     - Create, or drop, the ``obs_general`` view of the served generation.
       ``create_table`` creates it after ``obs_general_rows``, with ``schema_version``
       empty first when that is absent, and ``drop_table`` drops it before the table.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.carry_over_sessions`\ ``(source_schema)``
     - Replace the schema's ``django_session`` and ``cart`` rows with another schema's
       on the same server, in one transaction: the source's unexpired sessions that own
       a cart row, and each cart row whose observation (by OPUS ID) and session are both
       in this schema. Return what was copied; ``--carry-over-sessions-from``.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.insert_row`\ ``(table_name, row)``
     - Insert one row.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.upsert_row`\ ``(table_name, key_name, row)``
     - Insert one row, updating it if its key is already present. The key column is
       written on an insert and never assigned on an update.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.insert_rows_keeping_existing`\ ``(table_name, key_name, rows)``
     - Insert rows, leaving alone any whose key a stored row holds, while a value a
       column cannot hold still fails; the ``mult_group`` insert.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.lock_first_row`\ ``(table_name, column, where, where_params, order_by)``
     - Lock the first row a WHERE clause selects in descending ``order_by`` order,
       passing over rows another session has locked, and return one column of it, or
       None; the bundle claim.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.lock_row`\ ``(table_name, columns, where, where_params)``
     - Lock the one row a WHERE clause selects until the caller's transaction ends,
       passing over it when another session holds it, and return the named columns, or
       None; recovery's hold on a bundle's registry row.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.set_idle_timeout`\ ``(seconds)``
     - Set how long the server keeps the connection open while it sends nothing; the
       connections that hold an ``import_process`` row's lock, or a bundle's registry
       row, while they wait idle.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.last_insert_id`\ ``()``
     - The automatic key the connection's last insert generated; an ``import_process``
       row's id.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.set_next_id`\ ``(table_name, next_id)``
     - Make the next row a table's auto-increment key hands out take a given id; the
       re-created ``user_searches``.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.try_named_lock`\ ``(name)``
     - Take a named lock for the connection's life, without waiting, and
       return whether it was granted. The server frees it when the connection closes,
       however the process holding it ends; the importers' and the writers' locks, and
       the generation commands' lock.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.release_named_lock`\ ``(name)``
     - Free a lock ``try_named_lock`` took on this connection.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.holds_named_lock`\ ``(name)`` / :meth:`~opus_import.importdb.super.ImportDBSuper.named_lock_holder`\ ``(name)``
     - Whether this connection holds a named lock; the server's id of the connection
       that holds one, or None when it is free, which is how a stopped process's lock is
       told from a live one's.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.is_retryable_error`\ ``(exc)`` / :meth:`~opus_import.importdb.super.ImportDBSuper.is_duplicate_key_error`\ ``(exc)``
     - Whether a failure, the driver's error or an ``ImportDBError`` raised from one, is
       a deadlock or a lock wait that timed out; or a duplicate primary or unique key.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.delete_rows`\ ``(table_name, where=None, where_params=None, *, all_rows=False)``
     - Delete the rows a WHERE clause selects. With no clause it deletes nothing and
       raises, so a clause that came out empty cannot empty the table; ``all_rows=True``
       is the one way to delete every row.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.delete_joined_rows`\ ``(table_name, join_column, parent_table, parent_column, where, where_params)``
     - Delete a table's rows whose ``join_column`` names a parent row a WHERE clause
       selects, by joining the parent; the parent rows stay. The clause names the
       parent's columns qualified by
       :attr:`~opus_import.importdb.super.ImportDBSuper.JOINED_PARENT_ALIAS`, and every
       value in it is a placeholder. The per-bundle delete reaches a child's rows through
       ``obs_general`` this way.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.general_select`\ ``(cmd, param_list=None)``
     - Run a query the caller assembled and return every row.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.stream_select`\ ``(cmd, param_list=None)``
     - Run a query the caller assembled and yield its rows as the server sends them,
       through an unbuffered cursor, so a scan of a large table never holds the whole
       result in memory. The caller reads every row before it issues another statement
       on the connection. Finalization's mult step reads the observation tables this
       way.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.list_junction_mismatches`\ ``(table_name, column, junction, observation_column, first_id=None)``
     - How many observations' ``mult_list`` lists disagree with the column's junction
       table, and the least ``obs_general`` id among them, from ``first_id`` on when it
       is given; ``--validate``.
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.find_column_max`\ ``(table_name, column_name)``
     - The largest value in a column.
   * - :meth:`~opus_import.importdb.index_build.ImportDBIndexBuild.read_table_keys`\ ``()``
     - Every table's keys as the server reports them, as
       :class:`~opus_import.table_keys.TableKey` values.
   * - :meth:`~opus_import.importdb.index_build.ImportDBIndexBuild.add_keys_statements`\ ``(table_name, schema, keys, space_budget)``
     - The statements that add a table's plain keys: which keys share a statement is the
       brand's, each statement carrying its estimated space and sort, how many indexes it
       builds, and :func:`~opus_import.importdb.index_build.key_label` of its keys, so
       that every brand's timings name keys alike. Under a budget no statement's estimate
       passes it unless it adds one key that alone does. The MySQL brand estimates each
       key in order and takes the keys in order into one ``ALTER TABLE`` until the next
       would pass the budget; the PostgreSQL brand gives each key a statement of its own,
       its index and its ``upper()`` twin, with no estimate.
   * - :meth:`~opus_import.importdb.index_build.ImportDBIndexBuild.add_foreign_key_statement`\ ``(table_name, key)``
     - One statement that adds a foreign key.
   * - :meth:`~opus_import.importdb.index_build.ImportDBIndexBuild.add_foreign_keys`\ ``(statements)``
     - Add foreign keys one at a time: on MySQL without checking the rows already
       there, on PostgreSQL checking them.
   * - :meth:`~opus_import.importdb.index_build.ImportDBIndexBuild.index_space_budget`\ ``(server_tmpdir)``
     - The temporary space the builds running at once share, or None for none.
   * - :meth:`~opus_import.importdb.connection.ImportDBConnection.close`\ ``()``
     - Close the connection.
   * - :meth:`~opus_import.importdb.connection.ImportDBConnection.socket_descriptor`\ ``()``
     - The file descriptor of the connection's socket, or None with no open connection,
       so a forked pool worker can close it without a word sent on it
       (:ref:`dev_guide_import_db_inherited`).
   * - ``_run_statement(cur, cmd, param_list)``
     - Run one statement on a cursor of the brand's driver
       (:ref:`dev_guide_import_db_statements`).
   * - ``_translate_error(error)``
     - The import's error for a failure of the brand's driver, or None for any other
       failure.
   * - ``_set_foreign_key_checks(enabled)``
     - Turn the connection's foreign key checks on or off, for
       :meth:`~opus_import.importdb.connection.ImportDBConnection.foreign_keys_unchecked`;
       a brand that cannot changes nothing and sets
       :attr:`~opus_import.importdb.connection.ImportDBConnection.keeps_foreign_keys_checked`.
   * - ``_read_table_names()``
     - The names of the schema's base tables, in any order, for ``table_names``.
   * - ``_read_columns(table_name)``
     - A table's columns from the server's catalog, in the shape a packaged schema has,
       the OPUS ``field_type`` mapped back from the server's type, for ``table_info``.
   * - ``_create_table_statement(definition, keys, *, if_not_exists)``
     - The ``CREATE TABLE`` for a neutral definition and the keys it is created with
       (:ref:`dev_guide_import_db_definition`).
   * - ``_drop_table_statement(table_name)`` / ``_rename_tables_statement(renames, schemas)`` / ``_analyze_table_statement(table_name)``
     - The statement that drops a table, after anything that must go first; the one
       statement, or statements the server runs as one transaction, that applies several
       renames at once; the one that recomputes a table's statistics.
   * - ``_execute_waiting_for_locks(cmd, what, *, lock_wait_timeout_s, attempts)``
     - Run a DDL statement with a bounded wait for its locks, tried again when the wait
       times out; the swap's rename.
   * - ``_settle_table(table_name)``
     - Send what settles a table for reading, logging each statement and sending none
       in a read-only run.
   * - ``_obs_general_type()``
     - What ``obs_general`` is in the brand's catalog, or None when it is absent, so that
       ``create_table`` gives a table without its view one.
   * - ``_insert_packet(table_name, column_names, rows)`` / ``_upsert_packet(table_name, key_name, column_names, rows)``
     - Send one statement that inserts a packet of rows, or inserts them updating any
       already present.
   * - ``_update_matched_rows(cmd, params, failure)`` / ``_update_changed_rows(cmd, params, failure)``
     - Send an ``UPDATE`` the layer rendered and return how many rows it matched, or
       changed.
   * - ``_counter_statement(table_name, column, key_column)`` / ``_advance_counter(cmd, table_name, key_column, key)``
     - The statement that adds one to a counter; sending it and returning the value it
       set.
   * - ``_repoint_cart_statements(generation)`` / ``_counted_writes(statements, failure)``
     - The statements that point the cart at a generation, with their parameters; sending
       statements as one transaction and returning each one's row count.
   * - ``_load_chunk(table_name, column_names, rows, start, end)``
     - Load one chunk of a bulk load by the brand's fast path as one transaction, raising
       :exc:`~opus_import.importdb.bulk_load.BulkLoadRefusedError` when the server refuses
       it (:ref:`dev_guide_import_db_bulk_load`).
   * - ``_wait_for_named_lock(name)`` / ``_free_named_lock(name)``
     - Take a named lock, waiting as long as it takes; free it.
   * - ``_prepare_index_session(workers, server_tmpdir)``
     - Set a connection's session up for building indexes.
   * - ``_size_index_sort(sort_bytes, key_count)``
     - Size a connection's sort memory for the next statement that builds indexes, from
       its largest key's estimated sort and how many indexes it builds.

The other concrete members are the constructor,
:meth:`~opus_import.importdb.connection.ImportDBConnection.open_sibling_connection`,
:meth:`~opus_import.importdb.index_build.ImportDBIndexBuild.build_indexes`,
:meth:`~opus_import.importdb.connection.ImportDBConnection.foreign_keys_unchecked`,
:meth:`~opus_import.importdb.catalog.ImportDBCatalog.table_exists`,
:meth:`~opus_import.importdb.rows.ImportDBRows.read_rows`,
:meth:`~opus_import.importdb.connection.ImportDBConnection.transaction`,
:meth:`~opus_import.importdb.super.ImportDBSuper.retrying`,
:meth:`~opus_import.importdb.connection.ImportDBConnection.failures_expected`,
``_simulated_count``, ``_changed_rows_update``, which gives ``conditional_update`` its
statement and which a brand overrides where its row count is the rows matched (as
PostgreSQL's does), ``_packet_rows``, which a brand overrides where its server limits
the parameters one statement binds (as PostgreSQL's does), the warning collector ``_make_warning_handler``, ``_restoring``,
which puts back what its body changed however the body ends, and ``_operation`` with the
``_enter``/``_exit`` pair it runs, together with the statement members
:ref:`dev_guide_import_db_statements` describes.

.. _dev_guide_import_db_step_queries:

A step's own queries
~~~~~~~~~~~~~~~~~~~~

A step that assembles a query for
:meth:`~opus_import.importdb.super.ImportDBSuper.general_select` or
:meth:`~opus_import.importdb.super.ImportDBSuper.stream_select`, or a WHERE clause for a
row operation, writes the SQL both brands read alike -- comparisons of numbers, ``=``
between text columns whose values come from one source, ``EXISTS``, ``DISTINCT``,
``MAX``, ``ORDER BY`` an integer, ``LIMIT``, a placeholder for every value -- and quotes
every identifier with
:meth:`~opus_import.importdb.connection.ImportDBConnection.quote_identifier`. Each part
whose form differs by brand it takes from the database object, which gives each brand a
form that selects, counts and orders the same rows on it:

.. list-table::
   :header-rows: 1
   :widths: 34 22 44

   * - Method
     - MySQL
     - PostgreSQL
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.count_nulls`\ ``(columns, source, param_list=None)``
     - ``SUM(<c> IS NULL)``, one per column
     - ``COUNT(*) - COUNT(<c>)``; both return the counts as integers, 0 over no rows
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.value_or_null_text`\ ``(column, field_type)``
     - ``IFNULL(<c>, 'NULL')``: the server's text of the number, a ``real4`` to 6
       significant digits and a ``real8`` with its shortest digits
     - The number's text through ``numeric``, under ``"C"``: a ``real4`` to 6
       significant digits and a ``real8`` with its shortest digits, never with the
       exponent MySQL's text has for the largest and smallest values
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.null_safe_equal`\ ``(column)``
     - ``<c> <=> %s``
     - ``<c> IS NOT DISTINCT FROM %s``
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.like_ignoring_case`\ ``(column)``
     - ``<c> LIKE %s``
     - ``upper(<c>) COLLATE "C" LIKE upper(%s)``
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.folded_text`\ ``(column)``
     - ``<c>``
     - ``upper(<c>) COLLATE "C"``, to equate, group and order text without case
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.repeated_values_query`\ ``(column, source, condition)``
     - ``SELECT <c> ... GROUP BY <c> HAVING COUNT(*) > 1``
     - ``SELECT MIN(<c>) AS <c> ... GROUP BY upper(<c>) COLLATE "C" HAVING COUNT(*) > 1``
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.in_values_condition`\ ``(column, values)``
     - ``<c> IN (%s,...)``, a placeholder per value
     - ``<c> = ANY(%s)``, the list bound as one array: a statement binds at most
       :data:`~opus_import.importdb.postgresql.connection.MAX_BOUND_PARAMETERS`
       parameters, which a long list of placeholders would pass
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.largest_integer`\ ``(table_name, column)``
     - The column's ``field_type``'s width, signed or not: 65,535 for ``mult.id``
     - The column's type in the application layout, which is signed: 32,767 for
       ``mult.id``

A step equates and groups an ASCII column's text without regard to case, orders it with
``_`` after every letter, and matches a text column with a ``LIKE`` pattern without
regard to case. On MySQL the schema's collations do it -- ``utf8mb4_0900_ai_ci``, and
``ascii_general_ci`` for an ASCII column -- so the methods pass a column as it is. On
PostgreSQL the application layout compares an ASCII column byte by byte and any other
text column with a nondeterministic collation, which ``LIKE`` refuses, so the methods
read ``upper()`` of the text under ``"C"``. An ASCII column's value is ASCII and ends in
no space, so that equates and groups it as ``ascii_general_ci`` does and orders it with
``_`` after every letter. A free-text value may hold any character, and a pattern is
matched with its upper case byte by byte, so an accent counts on PostgreSQL where
``utf8mb4_0900_ai_ci`` ignores it on MySQL. A step names no brand: the methods are the
whole of what differs.

.. _dev_guide_import_db_definition:

The table definition
~~~~~~~~~~~~~~~~~~~~

:func:`~opus_import.importdb.definition.table_definition` reads a table schema
(:ref:`dev_guide_table_schemas`) into a frozen
:class:`~opus_import.importdb.definition.TableDefinition`, and a brand renders its
``CREATE TABLE`` from that, never from the schema's entries. A definition holds the
table's name; its entries in schema order, each a
:class:`~opus_import.importdb.definition.ColumnDefinition` or a
:class:`~opus_import.importdb.definition.UniqueConstraint`; and the keys the schema
declares, as :class:`~opus_import.table_keys.TableKey` values. A column carries its
name, its ``field_type`` as the schema names it (``uint4``, ``varchar50``, ``mult_idx``,
...), whether it is ``NOT NULL``, its default as the schema writes it (None for none, for
null and for ``"NULL"``; an empty default is kept), whether it numbers the table's rows,
its ``field_charset``, an ``enum`` column's values, and the ``param_info`` form type of
the search field it is. Nothing in it is SQL: mapping a type to a server's type,
character set and collation is the brand's.

What the reader cannot read strictly it refuses with :exc:`ValueError`: a
``{"constraint": ...}`` entry other than ``CONSTRAINT <name> UNIQUE (<column>,...)``,
an enum whose values are not a plain ``'a','b',...`` list, and a referenced column on a
column that is not a foreign key. An entry carrying ``pi_referred_slug`` declares nothing
of the table and is skipped.

The catalog chooses the keys a table is created with -- the keep set for an
observation or mult table, every declared key for any other
(:ref:`dev_guide_import_db_keys`) -- and hands them to the brand beside the definition.

.. _dev_guide_import_db_pg_layout:

The PostgreSQL table layout
~~~~~~~~~~~~~~~~~~~~~~~~~~~

:mod:`opus_import.importdb.pg_layout` is the one definition of what an OPUS table is on
PostgreSQL: each column's type and collation, the indexes and their ``upper()`` twins,
the foreign keys, the ``obs_general`` view, and the name of every object. Its rules read
a neutral description of the tables, which no brand owns, rather than the table schemas
themselves; :mod:`~opus_import.importdb.pg_layout.schema_files` reads the import's table
schemas into that description. It sends nothing to a server.

:mod:`~opus_import.importdb.pg_layout.model`
    The description: a :class:`~opus_import.importdb.pg_layout.model.Table` of
    :class:`~opus_import.importdb.pg_layout.model.Column` values, each a kind of value
    (integer, floating-point, decimal, text, enum, binary, date and time, date, JSON)
    with its size -- an integer's or a floating-point number's declared bytes, a text's
    most characters, a decimal's digits, a time's fraction digits -- and its nullability,
    default, identity, whether its text is limited to ASCII, and the role of the search
    field it is (a string search or a mult field); the primary key, the keys in order,
    each part a column with a prefix and a direction; the foreign keys with what they do
    on update and delete; and a :class:`~opus_import.importdb.pg_layout.model.View` as
    the plain columns of one table. The description is checked as it is built: a key on
    a column the table lacks, or an integer of no width, is refused.
:mod:`~opus_import.importdb.pg_layout.names`
    Every name is made from its table and columns, never from a key's own name: a
    primary key ``<table>__pkey``, a unique index ``<table>__<columns>__key``, any other
    index ``<table>__<columns>__idx``, an ``upper()`` twin its index's name and
    ``__upper``, a foreign key ``<table>__<columns>__fkey``, an identity's sequence
    ``<table>__<column>__seq`` and an enum type ``<table>__<column>``, the parts joined
    by ``__``. A name longer than PostgreSQL's 63 bytes is cut at a character's boundary
    and ends in ``_`` and eight hexadecimal digits of the whole name's SHA-256, so two
    long names stay apart.
:mod:`~opus_import.importdb.pg_layout.column_types`
    The types. An integer takes the signed type of its declared width, whatever the
    source's sign: one or two bytes ``smallint``, three or four ``integer``, eight
    ``bigint``; ``obs_files.size`` is ``bigint`` and ``import_bundle.bundle_number``
    ``integer`` (``WIDENED_INTEGER_COLUMNS``). A value past the type's largest
    (``INTEGER_LIMITS``) is refused by whatever writes it, never widened into. In the
    application layout a column's class gives its type and collation: a mult field's
    text column takes the type of ``mult.id``; any other text column limited to ASCII
    or of a string-search field is ``c_upper``, collation ``"C"``; other text is
    ``icu_level1``, the nondeterministic ICU collation ``case_accent_insensitive``
    (locale ``und-u-ks-level1``) created in the schema; a date and time is
    ``timestamp with time zone``. A layout of one collation gives every text column
    that collation and no class.
:mod:`~opus_import.importdb.pg_layout.layout`
    The rules over a whole schema: each table's columns, primary key, indexes in the
    description's order, ``upper()`` twins (every index on a ``c_upper`` column in the
    application layout, or the columns a caller names), and foreign keys, each named.
    Two objects the layout would give one name, in the schema's namespace of relations
    or of types, are refused. A table laid out under two names gives the objects a
    rename of it renames.
:mod:`~opus_import.importdb.pg_layout.statements`
    The statements a layout is created by: ``CREATE TYPE`` and ``CREATE TABLE`` with the
    primary key alone, each identity naming its sequence; each index; the foreign keys,
    checked or added ``NOT VALID`` and validated apart, together or one at a time; the
    view, run as its invoker, created or replaced, of every row or of those a condition
    selects; an identity's restart; and the renames that follow a table's.
:mod:`~opus_import.importdb.pg_layout.schema_files`
    The adapter from the table schemas. It reads each through
    :func:`~opus_import.importdb.definition.table_definition`, so a ``field_type`` is a
    kind and a size, ``pi_form_type`` the search role, and an empty default no default.
    It describes each table as a finished import leaves it: every declared key, each
    ``CONSTRAINT ... UNIQUE`` entry as a unique key, and for a foreign key whose columns
    lead no key, a plain key on them, which finalization adds to an observation or mult
    table (:ref:`dev_guide_import_db_keys`); ``obs_general`` is the table
    ``obs_general_rows``, its view listing every column but the generation columns. For
    the brand, which creates a table at a time, it lays one table out in the application
    layout, and says which of the layout's indexes, twins and foreign keys stand for
    each key :mod:`opus_import.table_keys` names, so that the brand creates and keys a
    table with exactly the objects the whole schema's layout gives it. It names, too,
    the columns a packaged schema limits to ASCII, which the brand's writes hold to
    ASCII (:func:`~opus_import.importdb.pg_layout.schema_files.packaged_ascii_columns`).

.. _dev_guide_import_db_statements:

Sending a statement
~~~~~~~~~~~~~~~~~~~

:class:`~opus_import.importdb.statements.StatementRunner`, the base class of
:class:`~opus_import.importdb.super.ImportDBSuper`, is the one place a statement is sent.
It owns the control flow every statement shares, and a brand supplies only the two parts
that are its driver's: ``_run_statement``, how the driver runs one statement on a cursor,
and ``_translate_error``, which of the driver's errors become an
:exc:`~opus_import.importdb.errors.ImportDBError`.

``_execute`` sends one statement. It logs the statement when ``log_sql`` asks for it, and
in a read-only run skips one the caller marks as mutating. Given a cursor, it runs the
statement on it; given none, it opens one and commits once the statement has run, unless
a transaction holds the statement. Its driver's failure comes out of it untranslated, so
every caller goes through one of two helpers around it:

- ``_run`` sends one statement as a unit of its own. Its ``failure`` names what failed
  for the fatal log line, or is None when the caller reads the error and decides what to
  log, as the MySQL brand's ``USE`` of the schema and each brand's lock-waiting rename
  do. ``commit=False`` sends
  a session setting without a commit, so that setting it never ends a transaction the
  caller holds open.
- ``_statements`` is a context manager around a unit of several statements, or of one
  whose cursor the caller reads -- a row count, the server's report of an ``UPDATE``, a
  streamed result. The unit commits once its body returns, unless a transaction holds it
  or ``commit=False``; ``rollback=True`` rolls it back when it fails outside a
  transaction, for a unit that must not stay half applied, such as repointing the cart,
  carrying sessions over and a bulk load.

Either way a failure of the driver is logged as fatal, as ``<failure>: <driver's error>``,
unless failures are expected (:ref:`dev_guide_import_db_transactions`), and raised as an
``ImportDBError`` from the driver's error, which is where ``retrying`` reads its code. A
failure that is not the driver's is raised as it is, unlogged.
``_execute_and_fetchall``, ``_commit`` and ``_rollback`` are units of their own; a failed
rollback is raised unlogged, because its caller reports the failure that called for it.

A connection constructed without a logger gets
:data:`~opus_import.importdb.statements.NULL_LOGGER`, which discards what it is given, so
no caller tests for a logger before it logs. What a connection given no logger does
differently is only one thing: it leaves the process-wide warning handler alone
(:ref:`dev_guide_import_db_siblings`).

.. _dev_guide_import_db_transactions:

Transactions, retries and isolation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Several import processes can write one schema at once
(:ref:`dev_guide_import_steps_registry`), so every import connection sets its session to
``READ COMMITTED`` as it connects: a locking read locks only the rows it returns, and on
MySQL takes no gap locks either.

A wait for a row lock is bounded on each brand, and a wait that runs out is a failure
``retrying`` reads as retryable (below). On MySQL the server's
``innodb_lock_wait_timeout`` bounds it, which the import leaves as the server sets it,
50 seconds by default; on PostgreSQL the session's ``lock_timeout`` does, which the brand
sets to the same 50 seconds (:ref:`dev_guide_import_db_postgresql`).

Outside a transaction each statement commits as it runs.
:meth:`~opus_import.importdb.connection.ImportDBConnection.transaction` makes every statement the
body runs through the instance join one transaction instead, committed when the body
returns and rolled back when it raises; transactions do not nest, and a bulk load, which
commits each chunk itself, does not belong in one. When the rollback fails as well, the
connection is in doubt, and
:exc:`~opus_import.importdb.errors.RollbackError` is raised, naming both failures and
raised from the body's.

:meth:`~opus_import.importdb.super.ImportDBSuper.retrying` runs a body as one such
transaction, and runs it again when it fails with an error
:meth:`~opus_import.importdb.super.ImportDBSuper.is_retryable_error` accepts -- a
deadlock, or a lock wait that timed out -- after the next pause of
:data:`~opus_import.importdb.super.RETRY_SLEEPS`; the attempt after the last pause is the
final one. A failure its caller says it handles (``expected``), such as the duplicate key
a mult value's insert reads back, is raised at once, unlogged. Any other failure, the
final attempt's, and a ``RollbackError`` always, is logged as fatal with the last
statement run and raised. The body may run more than once, so it reads what it needs
inside itself. While it runs,
:meth:`~opus_import.importdb.connection.ImportDBConnection.failures_expected` keeps the write
methods from logging their own failures as fatal, since ``retrying`` decides which one
is.

.. _dev_guide_import_db_inherited:

Connections a pool worker inherits
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Every :class:`~opus_import.importdb.super.ImportDBSuper` adds itself, as it is
constructed, to a module-level weak set of the instances this process has created. A
forked pool worker (:ref:`dev_guide_import_steps_do_import_pool`) inherits every open
connection's socket, and
:func:`~opus_import.importdb.connection.close_inherited_connections` is how it lets go of
them: for each instance in the set it closes the descriptor
:meth:`~opus_import.importdb.connection.ImportDBConnection.socket_descriptor` returns with
:func:`os.close`, which sends nothing on the socket, so the session the import's process
holds is untouched; and it keeps the instance referenced for the rest of the worker's
life, so the driver's destructor never runs and never sends its quit message on a
descriptor number the worker may since have reused. A worker that kept the socket open
would keep the import's session alive after the import's process died. A brand that does
not implement :meth:`~opus_import.importdb.connection.ImportDBConnection.socket_descriptor` never
connected, and is passed over.

.. _dev_guide_import_db_read_only:

Read-only runs
~~~~~~~~~~~~~~

``--read-only`` sets a flag on the connection, and every mutating call passes
``mutates=True`` down to ``_execute``. A read-only run therefore **still executes
non-mutating statements** -- it really reads the database -- and logs each mutating one
with a ``[SIM]`` marker instead of running it. A read-only run's bulk loads take the
``INSERT`` path on either brand. On MySQL it therefore writes no scratch file, and it
leaves ``local_infile`` and ``sql_log_bin`` alone, though it sets the session's
``sql_mode`` as every MySQL connection does; on PostgreSQL its session is set as every
connection's is, as it connects. Log
messages branch on the flag too, so a
dropped table reads as ``[SIM] Dropped table`` rather than ``Dropped table``. A
read-only run against a schema the server does not have fails as it connects rather
than creating the schema.

What a read-only import would have written and later reads back is kept in the run
instead. A bundle registration writes no registry row, and keeps the row it would have
added in :attr:`~opus_import.context.ImportContext.planned_ranges`, so a bundle the
registry lacks takes its observation ids from the range it would have been given.
:meth:`~opus_import.importdb.rows.ImportDBRows.increment_counter` logs its ``UPDATE``
and returns the stored counter advanced by the run's own additions, so a new mult value
takes the id it would have. ``--join`` is refused with ``--read-only``: an importer whose
claims are never written would claim the same bundle for ever.

The layers answer for every brand: a table a read-only run would have created is not
added to the cached names, so nothing later expects it; ``update_row`` reports no row
matched and ``conditional_update`` reports -1, an outcome it cannot know;
``repoint_cart`` reports nothing moved; and ``named_lock`` takes no lock. A brand's own
hooks are never called for the writes a read-only run skips.

Warnings
~~~~~~~~

Every database operation runs its body inside ``with self._operation(name):``, which
calls ``_enter`` before it and ``_exit`` after it, however the body ends. At the
outermost one, ``_enter`` clears the record of executed statements and installs a
process-wide handler that collects Python warnings; ``_exit`` reports any warnings
together with the statements that produced them, so a warning read out of a log names
the SQL that caused it, and puts the previous handler back. Nesting is tracked, so an
inner operation does not clear an outer one's record. Because ``_exit`` runs on a raise
too, an operation that fails leaves neither the handler installed nor the nesting stack
unbalanced.

.. _dev_guide_import_db_brand_statements:

The brands side by side
~~~~~~~~~~~~~~~~~~~~~~~

Both brands give the layers and the steps the same results, each by means of its own.
The values a caller reads and sends, what a failure means, the named locks, the writes
of rows and a table's statistics are set side by side here; each brand's own section,
after this one, says the rest.

**Values read and sent.** A caller reads a value in the same form from either brand: a
single-precision number to six significant digits, a JSON value as its text, unparsed,
and a date and time as a naive :class:`datetime.datetime`; and a :class:`bool` it sends
is stored as the integer 1 or 0. MySQL's driver, mysqlclient, reads and sends values in
those forms itself. The PostgreSQL brand registers loaders on its connection alone that
read a ``real`` to six significant digits (:func:`opus_support.postgresql.mysql_float`),
a ``json`` or ``jsonb`` value as its text, and a ``timestamp with time zone`` as a naive
:class:`datetime.datetime` in UTC, and a dumper that sends a :class:`bool` as the
``smallint`` 1 or 0, in a statement's parameters and in a copy's text alike: the layout
has no ``boolean`` column, and an integer column refuses a ``boolean``. Every other value
goes as psycopg sends it, and the column's type takes it as it stores it: a naive
:class:`datetime.datetime` as a time in the session's zone, UTC; a NumPy number or
string as the Python one it stands for.

**Which failures mean what.** A failure of either brand's driver becomes an
:exc:`~opus_import.importdb.errors.ImportDBError` raised from it, and the brand's own code
for it -- MySQL's error number, PostgreSQL's SQLSTATE -- decides what
:meth:`~opus_import.importdb.super.ImportDBSuper.retrying` and the callers of
:meth:`~opus_import.importdb.super.ImportDBSuper.is_duplicate_key_error` do:

.. list-table::
   :header-rows: 1
   :widths: 30 25 45

   * - MySQL
     - PostgreSQL
     - Read as
   * - 1213, a deadlock
     - ``40P01``, and ``40001``
     - Retryable. ``40001`` is the SQLSTATE MySQL gives 1213, and PostgreSQL's failed
       serialization, which no isolation level the import uses raises.
   * - 1205, a lock wait timeout
     - ``55P03``
     - Retryable: the wait for a lock ran out
       (:ref:`dev_guide_import_db_transactions`).
   * - 1062, a duplicate key
     - ``23505``
     - A duplicate key.
   * - 1049, an unknown database
     - none
     - On MySQL, an absent schema, which the constructor then creates unless the
       connection is read-only. The PostgreSQL constructor finds an absent schema in the
       catalog rather than by a failure, and an absent database fails the connection.
   * - 1148, 2068, 3948, a refused ``LOAD DATA LOCAL``
     - none
     - On MySQL, a refused bulk load, which goes on with ``INSERT`` statements
       (:ref:`dev_guide_import_db_bulk_load`). The PostgreSQL brand loads no file.

**Named locks.** A named lock (:func:`~opus_import.importdb.lock_name`) behaves alike on
both brands in what the callers rely on: it belongs to the connection, not to a
transaction, so a commit or a rollback leaves it held; the server frees it when the
connection ends, however its process ends; a connection may take it again, and frees it
as many times; and a wait for one takes part in the server's deadlock detection. Where
each brand's lock lives is in its section.

.. list-table::
   :header-rows: 1
   :widths: 30 35 35

   * - Operation
     - MySQL
     - PostgreSQL
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.named_lock`
     - ``GET_LOCK`` with no timeout, ``RELEASE_LOCK``
     - ``pg_advisory_lock``, with ``lock_timeout`` set to no limit, transaction-locally,
       for the wait alone; ``pg_advisory_unlock``
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.try_named_lock`
     - ``GET_LOCK`` with no wait
     - ``pg_try_advisory_lock``
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.release_named_lock`
     - ``RELEASE_LOCK``
     - ``pg_advisory_unlock``
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.holds_named_lock`
     - ``IS_USED_LOCK`` is ``CONNECTION_ID()``
     - ``pg_locks`` shows the key granted to ``pg_backend_pid()``
   * - :meth:`~opus_import.importdb.super.ImportDBSuper.named_lock_holder`
     - ``IS_USED_LOCK``: a connection id, which ``KILL`` takes
     - ``pg_locks``: a backend's process id, which ``pg_terminate_backend`` takes

**Rows written.** Each write gives the caller the same on either brand: the same rows
stored, the same count, the same effect on a key a stored row holds, in the same
transactions. The statements differ:

.. list-table::
   :header-rows: 1
   :widths: 28 32 40

   * - Operation
     - MySQL
     - PostgreSQL
   * - ``insert_row``, ``insert_rows``
     - ``INSERT ... VALUES``
     - ``INSERT ... VALUES``; into a table with an identity column the row does not
       give, ``RETURNING`` the identity, which ``last_insert_id`` then gives. A packet of
       ``insert_rows``, ``upsert_rows`` or ``insert_rows_keeping_existing`` binds a
       parameter per column per row, so of a table too wide for
       :data:`~opus_import.importdb.rows.INSERT_PACKET_ROWS` rows within
       :data:`~opus_import.importdb.postgresql.connection.MAX_BOUND_PARAMETERS` it
       carries as many rows as fit
   * - ``last_insert_id``
     - ``LAST_INSERT_ID()``, the session's last generated key
     - What the connection's last ``insert_row`` returned, or 0, kept by the connection
       itself, so no other statement changes it
   * - ``upsert_row``, ``upsert_rows``
     - ``ON DUPLICATE KEY UPDATE``, every column but the key from the new row
     - ``ON CONFLICT (<key>) DO UPDATE`` the same columns from ``EXCLUDED``. The key is
       the table's one unique key in the layout of its packaged schema
       (:func:`~opus_import.importdb.postgresql.writes.conflict_target`); a table with
       another unique key beside its primary key, which no one target covers, or with
       no packaged schema, is refused
   * - ``insert_rows_keeping_existing``
     - ``ON DUPLICATE KEY UPDATE key = key``
     - ``ON CONFLICT DO NOTHING``, with no target, so a row meeting any unique key is
       passed over and any other failure still fails
   * - ``update_row``
     - The rows matched, from the connection's info
     - The row count, which is the rows matched: PostgreSQL writes every row an
       ``UPDATE`` selects
   * - ``conditional_update``
     - The row count, the rows changed: the server compares a row's stored image with
       its new one
     - The caller's condition ``AND`` some column ``IS DISTINCT FROM`` its new value,
       so the row count is the rows changed. Text is compared by its bytes (``COLLATE
       "C"``), a ``real`` cast to ``real`` and a date and time to ``timestamp(0) with
       time zone``, so a value equal once stored is no change (``_changed_rows_update``)
   * - ``increment_counter``
     - ``UPDATE ... = LAST_INSERT_ID(col + 1)``, then ``SELECT LAST_INSERT_ID()``
     - ``UPDATE ... RETURNING`` the value set
   * - ``repoint_cart``
     - ``UPDATE`` and ``DELETE`` with ``JOIN``, the OPUS ids matched under the
       column's collation, which ignores case
     - ``UPDATE ... FROM`` and ``DELETE ... USING``, on one cursor in one transaction,
       the OPUS ids matched by ``folded_text``
   * - ``delete_joined_rows``
     - ``DELETE c FROM ... JOIN``
     - ``DELETE ... USING``

**Statistics and settling.** ``analyze_table`` recomputes a table's statistics alone,
for a step that reads them next: the index build, and a swap's ``__new`` table.
``settle_table`` settles a table for reading once the import has finished writing it,
for the finishing step ``--analyze-tables``: its statistics, and whatever housekeeping
the brand's reads depend on. Each waits for the table's lock as long as it takes, and
``settle_table`` is refused inside a transaction.

.. list-table::
   :header-rows: 1
   :widths: 20 30 50

   * - Operation
     - MySQL
     - PostgreSQL
   * - ``analyze_table``
     - ``ANALYZE TABLE``
     - ``ANALYZE``, with ``lock_timeout`` lifted for its transaction
   * - ``settle_table``
     - ``ANALYZE TABLE``: InnoDB's reads depend on the key distribution alone
     - ``VACUUM (ANALYZE)``, in autocommit, with ``lock_timeout`` lifted for the session
       while it runs: PostgreSQL's reads depend on the statistics and on the visibility
       map (:ref:`dev_guide_import_db_postgresql`)

.. _dev_guide_import_db_mysql:

MySQL: ImportDBMySQL
~~~~~~~~~~~~~~~~~~~~

:class:`opus_import.importdb.mysql.ImportDBMySQL`, whose base
:class:`~opus_import.importdb.mysql_queries.MySQLQueries` gives the parts of a step's own
queries (:ref:`dev_guide_import_db_step_queries`).

The OPUS tables are one MySQL database, which the configuration's ``schema`` names; MySQL
has no level above it, and the brand ignores the configuration's ``database``. It
renders what the layers hand it -- a table definition, keys, packets of rows, a bulk-load
chunk -- as MySQL, reads MySQL's catalog, and writes whole the operations no layer
shares. It implements every member of the interface.

**Connecting.** The brand connects with mysqlclient, the driver the ``mysql`` extra
installs, and nothing else. The driver is imported defensively, so :mod:`opus_import`
imports without it; the brand constructed without it raises
:exc:`~opus_import.importdb.errors.ImportDBError` naming the extra to install. The
constructor connects without naming a database and then issues
``USE``; an unknown-database error makes it **create the schema** and retry, which is
why an import into a new schema needs no ``CREATE DATABASE`` first. A read-only
connection never creates it: an unknown database fails the run, with a fatal message
naming the schema. It then primes a
cache of every table name, reads the server version, and sets a strict SQL mode and the
``READ COMMITTED`` isolation level -- failing the run if it cannot do either. Last, it sets the session up for the import's writes:
it chooses the bulk-load path (:ref:`dev_guide_import_db_bulk_load`), and where the
server keeps a binary log it issues
``SET sql_log_bin = 0``, so the import's rows are not written to it a second time. An
account without the privilege for that gets one info line naming ``--skip-log-bin`` and
the grant instead, and the import goes on. The import's own connection is never closed
explicitly -- there is no destructor and no context manager -- and each statement is run
through its own cursor and committed immediately, except inside
:meth:`~opus_import.importdb.connection.ImportDBConnection.transaction`, where the statements
commit together when the transaction ends; the index build closes the sibling
connections it opens.

**Identifiers are validated, then quoted.** Every table, column and alias is matched
against ``[A-Za-z0-9_]+`` before it is wrapped in backticks. Backticks quote an
identifier but do **not** escape a backtick inside one, so validating the name is what
keeps a computed identifier from ending the quoting early. Every identifier OPUS uses --
from the schemas, from the configuration, from a bundle id -- fits that shape.

**Values are always parameters**, including None, which the driver renders as SQL NULL.
The DDL is the one exception: a column's default and its enum option list are formatted
straight into the ``CREATE TABLE``, which is safe only because both come from the table
schemas packaged with :mod:`opus_import` and never from input. A bulk load's values
travel in a scratch file rather than in the statement, written by
:func:`~opus_import.importdb.mysql.load_data_text` with the escapes the statement
reads; only the file's name is a parameter. Some statement builders
here interpolate a caller's ``where`` fragment and carry an explicit note saying so, as
does one in the base class; each is for trusted callers, and only the values inside
such a fragment are bound.

**The upsert needs MySQL 8.0.19.** ``ON DUPLICATE KEY UPDATE`` has to name each row's
new value indirectly, because one statement carries many rows, and the row alias MySQL
8.0.19 added is how: ``AS new`` names the row being inserted, so ``new.col`` is that
row's value for that column. The older ``VALUES(col)`` spelling is deprecated as of
8.0.20. **This is what puts the server floor at 8.0.19**, which the README and
:ref:`user_guide_installation` both state. Two details guard the edges: MySQL requires the
alias to differ from the table name, so a table called ``new`` gets the alias
``new_row`` instead (compared without regard to case, because MySQL folds identifiers
for this check); and the alias is emitted only alongside the clause that reads it,
because a row of nothing but the key has nothing to assign.

Each packet :meth:`~opus_import.importdb.rows.ImportDBRows.insert_rows` and
:meth:`~opus_import.importdb.rows.ImportDBRows.upsert_rows` hand it, of at most
:data:`~opus_import.importdb.rows.INSERT_PACKET_ROWS` rows, is one statement.

**The catalog.** ``_read_table_names`` reads the schema's base tables from
``INFORMATION_SCHEMA.TABLES``, and ``_obs_general_type`` reads there whether
``obs_general`` is a view, a table, or absent. ``_read_columns`` reads a table's columns
from ``INFORMATION_SCHEMA.COLUMNS`` -- each column's name, default, nullability, type and
character set -- and maps each type back to its ``field_type``
(:ref:`dev_guide_import_db_type_mapping`), an unsigned integer to the ``u`` form, and a
column in the ASCII character set carries ``field_charset`` ``ascii``. Any other type
raises :exc:`NotImplementedError`.

**Named locks** are ``GET_LOCK``'s, which belong to the server: the name
:func:`~opus_import.importdb.lock_name` gives holds a digest of the schema, so two
schemas on one server never share a lock, and fits MySQL's 64 characters whatever the
schema is called. Freeing a lock the connection does not hold returns 0 or NULL, with
no warning.

**Tables.** ``_create_table_statement`` renders the definition as one ``CREATE TABLE``,
the keys it is created with among its clauses: each column's type from its
``field_type`` (:ref:`dev_guide_import_db_type_mapping`); a text column in the schema's
character set, ``utf8mb4``, or, with ``field_charset`` ``ascii``, in ``CHARACTER SET
ascii COLLATE ascii_general_ci``; a plain or unique key named after its first column, as
the server would name it, and a foreign key left for the server to name, with ``ON
UPDATE CASCADE``. Every table is created with the InnoDB engine
(``default_engine``) and samples
:data:`~opus_import.importdb.mysql.STATS_SAMPLE_PAGES` leaf pages for its persistent
statistics (``STATS_SAMPLE_PAGES``), in place of the server's default of 20. The
optimizer chooses plans from those statistics, and 20 pages misjudge the row count of a
table whose pages hold very different numbers of rows, such as ``obs_ring_geometry``,
differently from one ``ANALYZE`` to the next, enough to switch the ring-radius search
between a fast plan and a slow one. A table with fewer leaf pages is read whole; the
larger sample lengthens the finalization's ``ANALYZE`` of the large tables. Dropping
``obs_general`` drops its view before its table, ``obs_general_rows``, since the view
reads the table.

**Renames.** ``_rename_tables_statement`` is one ``RENAME TABLE`` naming every rename of
the set, which MySQL applies atomically. A foreign key follows the table it references
through a rename, and a key name the server generated from the old table name is renamed
with it, so the table schemas are not read.

**Settling a table.** ``_settle_table`` sends ``ANALYZE TABLE``, the statement
``analyze_table`` sends, which recomputes the key distribution the optimizer plans from.
InnoDB's purge removes the old versions of changed rows by itself, in the background, so
the key distribution is all a settled table is given.

**Waits for a table's lock.** A statement that changes a table's definition waits for the
table's metadata lock as long as the session's ``lock_wait_timeout`` allows, a year by
default. A rename and a bounded re-creation of the view (``_execute_waiting_for_locks``)
lower it to the caller's bound for each attempt and put the session's value back after;
an attempt that times out is logged and tried again.

**The view.** ``create_obs_general_view`` is ``CREATE OR REPLACE ALGORITHM=MERGE SQL
SECURITY INVOKER VIEW`` of ``obs_general_rows``, with the served generation's condition,
its number written into the statement, when one is given; ``drop_obs_general_view``
drops it when the schema has it.

**Keys.** ``read_table_keys`` reads the plain, unique and primary keys from
``INFORMATION_SCHEMA.STATISTICS`` and the foreign keys from ``KEY_COLUMN_USAGE`` joined
to ``REFERENTIAL_CONSTRAINTS``; a ``FULLTEXT`` or spatial index is not a key.
``add_keys_statements`` estimates each key's temporary space as ``rows x (key bytes +
primary key bytes + 10) x 1.3``, with the rows ``INFORMATION_SCHEMA.TABLES`` counts, and
takes the keys in order into one ``ALTER TABLE`` until the next would pass the budget.
``index_space_budget`` is the free space of ``server_tmpdir``, or of the server's data
directory when that is less, when the server's host is this computer (``localhost``,
``127.0.0.1`` or ``::1``) and the space can be read, and None otherwise.
``_prepare_index_session`` records the server's ``innodb_ddl_buffer_size``, the
connection's share of the sort memory -- a quarter of the buffer pool divided by the
workers -- and ``innodb_ddl_threads``, and points ``innodb_tmpdir`` at ``[import]
server_tmpdir`` when that is set; ``_size_index_sort`` then sets
``innodb_ddl_buffer_size`` before each statement to its largest key's estimated sort,
within the share divided among the indexes the statement builds at once
(:ref:`dev_guide_import_steps_create_indexes`). ``add_foreign_keys`` adds the foreign
keys with ``foreign_key_checks`` off, an in-place change that reads none of the rows
already there. ``set_next_id`` is ``ALTER TABLE ... AUTO_INCREMENT = n``, which the server
takes past the largest id the table holds when ``n`` is no larger.

**Rows read.** ``general_select`` runs ``SELECT <cmd>`` and returns every row.
``stream_select`` runs the query through an unbuffered cursor (``SSCursor``) and fetches
:data:`~opus_import.importdb.mysql.STREAM_FETCH_ROWS` rows at a time; the connection
carries nothing else until the last row is read. ``list_junction_mismatches`` reads each
list as rows with ``JSON_TABLE``. ``lock_row`` and ``lock_first_row`` are ``SELECT ...
FOR UPDATE SKIP LOCKED``.

**Sessions carried over.** ``carry_over_sessions`` copies another database's
``django_session`` and ``cart`` rows from the same server, the expiry judged against
``UTC_TIMESTAMP()`` and sessions and OPUS IDs compared by their columns' collations. The
source named as this schema, compared without regard to case as a server with
``lower_case_table_names`` set compares names, and a read-only connection are refused
before any statement.

**The idle timeout.**
:meth:`~opus_import.importdb.super.ImportDBSuper.set_idle_timeout` sets the session's
``wait_timeout``, which limits a connection idle outside a transaction and inside one.
``interactive_timeout`` is left alone: the import does not connect as an interactive
client.

.. _dev_guide_import_db_postgresql:

PostgreSQL: ImportDBPostgreSQL
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

:class:`opus_import.importdb.postgresql.ImportDBPostgreSQL`

The OPUS tables live in one schema of one database, as the web application reads them
(:ref:`user_guide_installation_configuring`): the brand connects to the configuration's
``database`` and puts its ``schema`` alone on the ``search_path``. The brand is a
package, :mod:`opus_import.importdb.postgresql`, whose modules are layers in the way the
brand-independent ones are, each the base class of the next:

- :mod:`~opus_import.importdb.postgresql.connection`, directly above
  :class:`~opus_import.importdb.super.ImportDBSuper`: connecting, the session, quoting,
  the statement runner's two driver hooks, which failures mean what, and the idle
  timeout.
- :mod:`~opus_import.importdb.postgresql.catalog`: the table names and a table's
  columns.
- :mod:`~opus_import.importdb.postgresql.locks`: the named locks.
- :mod:`~opus_import.importdb.postgresql.ddl`: creating, dropping, renaming, analyzing
  and settling a table, and the ``obs_general`` view.
- :mod:`~opus_import.importdb.postgresql.keys`: reading and building a table's keys, and
  an identity's next id.
- :mod:`~opus_import.importdb.postgresql.writes`: inserts, upserts, updates, counters,
  the cart and deletes.
- :mod:`~opus_import.importdb.postgresql.reads`: a caller's queries, whole or streamed, a
  column's largest value, the junction comparison and row locks.
- :mod:`~opus_import.importdb.postgresql.copy_load`: the bulk load, and the foreign key
  checks it keeps.
- :mod:`~opus_import.importdb.postgresql.sessions`: the sessions and carts carried over
  from another schema.
- :mod:`~opus_import.importdb.postgresql.queries`: the parts of a step's own queries
  (:ref:`dev_guide_import_db_step_queries`).

The brand implements every member of the interface.

**Connecting.** The brand connects with psycopg, the driver the ``postgresql`` extra
installs, and nothing else. The driver is imported defensively, so :mod:`opus_import`
imports without it; the brand constructed without it raises
:exc:`~opus_import.importdb.errors.ImportDBError` naming the extra to install, and never
simulates. The configuration's ``host`` is libpq's: a host name, an address, or the
directory of the server's Unix socket, whose port libpq takes from ``PGPORT`` when the
host does not name one. Everything the session needs is given in the connection's
``options``, so that it holds from the first statement and no rollback undoes it:

.. list-table::
   :header-rows: 1
   :widths: 35 65

   * - Setting
     - Why
   * - ``search_path``, the schema alone, quoted
     - Every unqualified name the layers send resolves in the schema.
   * - ``TimeZone`` ``UTC``
     - A ``timestamp with time zone`` is read and written in UTC
       (:ref:`dev_guide_import_db_brand_statements`).
   * - ``default_transaction_isolation`` ``read committed``
     - What :ref:`dev_guide_import_db_transactions` asks of every connection.
   * - ``lock_timeout`` 50 seconds
     - The bound on a wait for a row lock (:ref:`dev_guide_import_db_transactions`). A
       statement that changes a table's definition lifts it, and a swap's rename and the
       view's bounded re-creation set their own bound (below); so does a wait for a
       named lock.

The client encoding is UTF-8 and the application name ``opus_import``, which
``pg_stat_activity`` shows. A server older than PostgreSQL 16 is refused. The
constructor then looks for the schema in ``pg_namespace`` and, if it is absent, takes
the named lock ``create_schema`` for the schema, looks again, and creates it with
``CREATE SCHEMA`` if it is still absent, logging a warning, before it frees the lock: of
several connections opened at once on a schema that does not exist, one creates it and
the others find it, where of two ``CREATE SCHEMA`` statements of one name sent at once
PostgreSQL fails the second on the duplicate name. A read-only connection never
creates the schema, and an absent schema fails the run. The database itself is never
created. Last, it fills the cache of the schema's table names.

**Statements.** Outside a transaction each statement commits as it runs
(:ref:`dev_guide_import_db_transactions`): the connection is not in autocommit, and the
statement layer commits each unit. A statement that fails outside a transaction is
rolled back at once, because PostgreSQL refuses every later statement of a transaction
one has failed in, where MySQL goes on; inside
:meth:`~opus_import.importdb.connection.ImportDBConnection.transaction` the
transaction's own rollback does it, so a failure inside a transaction ends the whole
transaction. Every identifier is matched against ``[A-Za-z0-9_]+``, refused past
PostgreSQL's 63 bytes, which it would otherwise cut to name another object, and
double-quoted in its exact case; ``obs_general`` is rendered as ``obs_general_rows``,
except as a schema's name, which is quoted as it is. Any of psycopg's errors becomes an
:exc:`~opus_import.importdb.errors.ImportDBError` raised from it, with its text, and its
SQLSTATE says what it means (:ref:`dev_guide_import_db_brand_statements`).

**The catalog.** ``_read_table_names`` reads the schema's base tables from
``information_schema.tables``, and so does ``_obs_general_type``, which
says whether ``obs_general`` is a view, a table, or absent. ``_read_columns`` reads a
table's or a view's columns from ``pg_catalog``: each column's name, its default's
expression, its nullability as ``attnotnull`` holds it -- which a ``NOT NULL`` constraint
PostgreSQL 18 and later record in ``pg_constraint`` under a name of its own leaves as it
is -- and its type. A type maps back to the ``field_type`` the layout gives it: an integer
the signed ``field_type`` of the widest width its type stands for (``smallint``
``int2``, ``integer`` ``int4``, ``bigint`` ``int8``), ``real`` ``real4``, ``double
precision`` ``real8``, ``character varying(N)`` ``varcharN``, ``text`` ``text``,
``jsonb`` ``json``, ``bytea`` ``binary32``, a ``timestamp`` ``datetime``, an enum type
``enum``. Any other type raises :exc:`NotImplementedError`. A default that is a literal
cast to its column's type is read as the literal's text, a null default as none, and any
other, such as a number, as it is written. No column carries a ``field_charset``.

**Named locks** are session-level advisory locks on a 64-bit key: the first 16
hexadecimal digits of the SHA-1 digest a :func:`~opus_import.importdb.lock_name` ends in,
read as a signed integer (:func:`~opus_import.importdb.postgresql.locks.advisory_lock_key`).
A name not from :func:`~opus_import.importdb.lock_name` has no key and is refused. An
advisory lock is the database's: two databases on one server hold separate locks of one
name, and two schemas of one database share every lock that names them both.
``pg_locks`` shows a 64-bit key as its high half in ``classid`` and its low half in
``objid``, with ``objsubid`` 1. Freeing a lock the connection does not hold sends a
warning to the client, which the import discards. An advisory lock is the session's, not
the transaction's, but PostgreSQL
refuses every statement in a transaction a statement failed in: so freeing a lock, and
asking whether this connection holds one, first rolls back a transaction the server has
aborted, and a lock is freed whatever its body left the transaction in. A statement that
fails outside a transaction, by the server's error or by an interrupt such as
:exc:`KeyboardInterrupt`, has its transaction rolled back before the failure is raised
as it was.

**Tables, as the layout gives them.** Every object a table is created with has the type,
the name and the definition the PostgreSQL layout gives it
(:ref:`dev_guide_import_db_pg_layout`): ``_create_table_statement`` lays the table's
definition out in the application layout, a mult field's text column taking the type of
the packaged ``mult.id``
(:func:`~opus_import.importdb.pg_layout.schema_files.described_table_layout`), keeps of
its indexes, ``upper()`` twins and foreign keys those of the keys the table is created
with (:func:`~opus_import.importdb.pg_layout.schema_files.created_layout`), and sends the
layout's own statements: its enum types and the table with its primary key, then each
index and twin, then the foreign keys, checked. They are one transaction, which first
takes a transaction-level advisory lock that serializes creations in the schema, so two
processes creating one table or one enum type never race, and creates the ICU collation
the layout gives text (``CREATE COLLATION IF NOT EXISTS``) when the table has such a
column, so whichever table is created first creates it. With ``ignore_if_exists`` the
table's statements are a ``DO`` block run only when ``to_regclass`` finds no table of the
name once the lock is held. The brand sets nothing on a table's statistics; ``ANALYZE``
gathers them as the server's own settings say. Dropping a table drops its enum types
too, which PostgreSQL keeps apart from it; its sequence, indexes and constraints go with
it.

**Renames.** PostgreSQL renames none of a table's objects with it, so
``_rename_tables_statement`` lays each table out from its schema under its old name and
under its new one and renames every object the layout names from the table's name --
the primary key, each index and twin, each foreign key out of the table, the identity's
sequence and each enum type -- from the one name to the other
(:func:`~opus_import.importdb.pg_layout.layout.renamed_objects`), right after the table,
in the one transaction that renames every table of the set. A swap's live table moves
to its ``__old`` or ``__prev`` name before the ``__new`` table takes its name, so every
name the incoming objects take is free; the names a table's objects take under the
``__new``, ``__old`` and ``__prev`` names of every packaged table collide with no other,
and none is the name it has under the final one, which
``tests/opus_import/test_importdb_postgresql_ddl.py`` checks. A foreign key into a
renamed table is named from the table it is on and follows the renamed table by its
identity. Every object the layout names must exist, so an observation or
mult table is renamed only once finalization has built its keys. Before anything is
renamed, ``_check_table_objects`` reads each table's indexes, foreign keys out of it,
owned sequences and enum types from the catalog and compares them with the ones its
layout gives it (:func:`~opus_import.importdb.pg_layout.layout.named_objects`): a table
that lacks one or holds another was not built from this release's table schemas, and
the rename fails naming the table and each missing and unexpected object, with nothing
renamed. From PostgreSQL 18 a
``NOT NULL`` column carries a constraint named ``<table>_<column>_not_null`` from the
name the table had when it was created; a rename leaves it, since no statement names it
and its name is the table's own, where PostgreSQL 16 and 17 record none. A table created
under the same temporary name while those names are held gets each with a number
appended, and swaps in as the first did.

**Settling a table.** ``_settle_table`` sends ``VACUUM (ANALYZE)``, which marks each
page whose rows every transaction sees all-visible in the table's visibility map, and
then recomputes the statistics as ``ANALYZE`` does. An index-only scan reads a row's
table page unless the map marks the page all-visible, so a table settled this way
answers such a scan from its index alone. The vacuum takes a lock that leaves the
table's readers and writers free, and rewrites nothing. ``VACUUM`` runs in no
transaction block and in no string of several statements, so it is sent alone with the
connection in autocommit: the session's ``lock_timeout`` is read and set to no limit for
the session, in one transaction that commits, and the connection is put in autocommit;
however the vacuum ends, the connection then leaves autocommit and ``lock_timeout`` gets
back the value read. A failure is logged and raised as every statement's is
(:ref:`dev_guide_import_db_statements`), and a read-only run logs the vacuum and sends
nothing, not the read of ``lock_timeout`` either.

**Waits for a table's lock.** A statement that changes a table's definition, analyzes it
or builds its keys, and the unbounded view, lifts ``lock_timeout`` for its own
transaction and gives it back after, so that it waits for the table's lock as long as it
takes; the vacuum that settles a table lifts it for the session while it runs. A rename
and a bounded re-creation of the view (``_execute_waiting_for_locks``) set
``lock_timeout`` to the caller's bound for each attempt; an attempt that times out, or
that the server ends to break a deadlock with a reader, is rolled back whole, logged and
tried again. While a rename waits, a reader that asks for one of its tables waits behind
it; once it commits, a reader's next statement finds the new table under the name.

**The view.** ``create_obs_general_view`` replaces ``obs_general`` with the layout's view
of ``obs_general_rows`` (``CREATE OR REPLACE VIEW`` run as its invoker), with the served
generation's condition when one is given; ``drop_obs_general_view`` drops it when the
schema has it. The view's transaction first takes the advisory lock that serializes the
creation of tables in the schema, on every path that creates or replaces it: after
``create_table`` creates ``obs_general_rows`` or finds it without its view, and in a
generation command's re-creation. ``CREATE OR REPLACE VIEW`` of a view the schema lacks
inserts the view's row type, and of two connections doing so at once the second would
fail on the duplicate, so under the lock one creates the view and the others replace it
in turn. A bounded re-creation's bound covers the wait for that lock too. The locks are
always taken in one order: a generation command's named lock, held for the command;
then the creation lock, held to the end of one statement's transaction; then the view's
own lock. A transaction holding the creation lock is one statement's, which waits for
locks on tables and on the view but never for a named lock, and no table or view is
created inside a caller's transaction, so a wait for the creation lock closes no cycle.
PostgreSQL replaces a view in place only when the new one keeps each column of the old,
in its place and with its type; when it refuses, the failure says that the view in the
schema was not made from this release's ``obs_general`` table schema.

**Keys.** ``read_table_keys`` reads ``pg_index`` and ``pg_constraint``: an index whose
every part is a column is a primary, unique or plain key, and an ``upper()`` twin, whose
parts are expressions, is not a key, so finalization finds nothing missing that the
layout built and builds a key's twin with it. ``add_keys_statements`` gives one statement
per key, the layout's index and its twin, labeled by
:func:`~opus_import.importdb.index_build.key_label`; ``add_foreign_key_statement`` the
layout's foreign key, named from its table and columns, which ``add_foreign_keys`` adds
checked against the rows already there. A build sorts within the server's
``maintenance_work_mem`` and uses up to its ``max_parallel_maintenance_workers``: the
import's configuration grants it connections (``index_workers``), not the server's
memory or processors, so ``_prepare_index_session`` and ``_size_index_sort`` set
nothing, and no estimate is made: ``index_space_budget`` is None, since ``server_tmpdir``
names a directory of MySQL's server. ``set_next_id`` restarts the table's identity at
the id given, or past the largest id the table holds when that is no larger; it reads
the largest id and restarts the identity in one transaction that locks the table first,
so that no row is inserted between the two.

**Text written.** Before any row is sent, and before an update sends the values it
assigns, the text bound for an ASCII column is checked
(:func:`~opus_import.importdb.postgresql.writes.text_problem`): it holds ASCII alone, as
MySQL's ``ascii`` character set does, and no value that ends in a space, since ``"C"``
compares a trailing space that ``ascii_general_ci`` ignores. A value that breaks either
fails the write, logged, naming the table, the column, its class and the row's number in
the write, and nothing of the write is sent. A free-text column, of either class, takes
any text without a NUL, where ``utf8mb4`` on MySQL takes a NUL too. The ASCII columns are the ``c_upper`` columns,
read once a table from the collations of its columns, that the table's packaged schema
limits to ASCII
(:func:`~opus_import.importdb.pg_layout.schema_files.packaged_ascii_columns`); a table no
packaged schema is named for has every ``c_upper`` column checked. They are read again
whenever the catalog's cache of the table is cleared.

**What a caller can see differ between the brands.** A packet of upserts holding one key
twice fails on PostgreSQL, where MySQL takes the later row; a keeping insert takes no
lock on a stored row it passes over, nor a conditional update on a matched row it
leaves; an enum takes its labels in their exact case alone; text holding a NUL is
refused; a ``real`` takes NaN; a counter's update leaves ``last_insert_id`` as it was;
and ``SUM`` over a ``smallint`` or ``integer`` column gives an :class:`int` where
MySQL's gives a :class:`decimal.Decimal`.

**Rows read.** ``general_select`` runs ``SELECT <cmd>`` and returns every row, each value
read as above. ``stream_select`` declares the query as a server-side cursor
(:data:`~opus_import.importdb.postgresql.reads.STREAM_CURSOR_NAME`) and fetches
:data:`~opus_import.importdb.postgresql.reads.STREAM_FETCH_ROWS` rows at a time.
Outside a transaction, a stream that ends early
-- a fetch the server fails, or a reader that closes it -- rolls its transaction back,
so the connection is left idle and holds no lock on what it read.
``list_junction_mismatches`` reads each list as
rows with ``jsonb_array_elements``, each element cast to an integer, and a column
holding JSON that is not an array fails the comparison. ``lock_row`` and
``lock_first_row`` are ``SELECT ... FOR UPDATE SKIP LOCKED``.

**A failure inside a transaction.** PostgreSQL ends a transaction at its first failed
statement, so a caller that expects a failure must not go on inside the transaction it
failed in. The one that does expect one, the mult import's insert of a new value, runs
it through :meth:`~opus_import.importdb.super.ImportDBSuper.retrying`, which rolls the
transaction back before raising the duplicate key it was told to expect, and reads the
stored row back afterwards, outside it; every other caller that goes on after a failure
catches it outside a transaction.

**Sessions carried over.** ``carry_over_sessions`` copies another schema's
``django_session`` and ``cart`` rows: the source is a schema of the connection's own
database, since a statement reaches no other database, and a source the database lacks
fails the first read, before anything is written. The source's tables are qualified by
its schema, the expiry is judged against ``statement_timestamp()``, and since each
schema's text columns may have a collation of their own, sessions are compared by their
bytes and OPUS IDs by their bytes folded to upper case. The source named exactly as this
schema, which PostgreSQL's names compare by their case, and a read-only connection are
refused before any statement.

**The idle timeout.**
:meth:`~opus_import.importdb.super.ImportDBSuper.set_idle_timeout` sets both
``idle_session_timeout`` and ``idle_in_transaction_session_timeout``, so that a
connection idle outside a transaction and one idle inside one are both limited. A
timeout past the largest PostgreSQL takes, about 24.8 days, is set to 0, which is no
limit; a year (:data:`~opus_import.import_processes.LOCK_CONNECTION_IDLE_SECONDS`) is
therefore no limit.

.. _dev_guide_import_db_bulk_load:

The bulk load
~~~~~~~~~~~~~

:meth:`~opus_import.importdb.bulk_load.ImportDBBulkLoad.bulk_load_rows` writes the observation
rows: every ``obs_`` table's rows, ``obs_files``' among them. Its flow is every brand's
-- the chunks, each chunk's transaction and guard, and the fall back to ``INSERT``
statements from the chunk a server refuses on -- and the brand loads one chunk its
fastest way (``_load_chunk``): MySQL by ``LOAD DATA LOCAL INFILE`` from a scratch file,
PostgreSQL by ``COPY ... FROM STDIN``. :class:`~opus_import.steps.do_import_index.TableRowSink` loads a table
each time ``[import] transaction_rows`` of its rows wait, and the rest at the end of
:func:`~opus_import.steps.do_import_index.import_one_index`. Each chunk runs under the
bundle's guard (:class:`~opus_import.import_processes.BundleGuard`, a
:class:`~opus_import.importdb.bulk_load.LoadGuard`): the chunk is one transaction, on the
``INSERT`` path as well, whose first statement advances the bundle's ``rows_done`` in the
bundle registry and whose commit an importer drawing from the queue makes only while it
holds its lock. The ``mult`` rows
are not loaded: each is inserted the moment its value is met
(:ref:`dev_guide_import_steps_do_import_mult`), because its value must never be written
over another row's.

**Chunks.** The rows go in chunks of at most ``[import] transaction_rows`` (100,000 by
default), each loaded and committed as one transaction, so a killed import rolls back at
most one chunk, and a MySQL server holds at most one chunk's undo. The import log says
which path each invocation took, on a line beginning ``Bulk load path:``, with the
reason when it is the ``INSERT`` path.

**MySQL: the text.** The rows are written as the text ``LOAD DATA`` reads by default: fields
separated by tabs, rows ended by newlines, ``\N`` for NULL, and a backslash before each
tab, newline, carriage return, NUL or backslash in a value. The statement names those
rules beside ``CHARACTER SET utf8mb4``, which is required because it reads the file in
the schema's character set and ignores ``SET NAMES``. Never CSV: quoting rules differ
between readers, and these escapes do not.
:func:`~opus_import.importdb.mysql.load_data_text` renders each value the way
``insert_rows`` would have sent it, so the two paths store the same thing: a float by its
``repr``, which names the exact double; a boolean as ``1`` or ``0``; and anything else,
a JSON string included, as its text. A test in the import suite writes the same rows both
ways into two tables and compares what the server stored.

**MySQL: the scratch files.** Each chunk is written to a file of its own, made by
:func:`tempfile.mkstemp` in ``[import] scratch_dir`` (the system temporary directory by
default) with the table's name as its prefix, so two imports sharing the directory never
write or load each other's file. The rows are written to it one at a time from the list
the import built, never copied into a second one, and the file is deleted when its load
ends, whether the load succeeded or not.

**MySQL: the check.** ``LOAD DATA LOCAL`` behaves as though ``IGNORE`` were given, even under
``STRICT_ALL_TABLES``: a row whose primary or unique key is already present is skipped,
and a value its column cannot hold is converted, each with a warning rather than an
error. So after every load the server's counts for the statement are read -- the
connection's info string, ``Records``, ``Deleted``, ``Skipped`` and ``Warnings`` -- and a
load that read fewer rows than its file holds, skipped any, or warned at all is rolled
back and raised as :exc:`~opus_import.importdb.errors.ImportDBError`, with the first
warning's text from ``SHOW WARNINGS``. That check is the only thing that makes a key
reject a duplicate on this path. The counts belong to the connection's last statement,
so another connection loading into the same tables at the same time cannot change them.

**MySQL: the path, and the fallback.** The connection is opened with ``local_infile`` allowed
when ``[import] bulk_load`` is true, which is the default. The constructor then reads
the server's ``local_infile``; if it is off, the import turns it on with ``SET GLOBAL
local_infile = ON`` where the account may, and otherwise writes with ``INSERT``
statements, as ``insert_rows`` does. A load the server or the connection refuses later
(errors 1148, 2068 or 3948) does the same, from that chunk on. The ``Bulk load path:``
line and the statement an operator would run are logged at
info level, because a warning would read as a defect in the import rather than in the
server's settings. :ref:`user_guide_database_server_settings_mysql` lists the server
settings an import benefits from.

**PostgreSQL: the copy, the check and the path.** Each chunk is one ``COPY <table>
(<columns>) FROM STDIN`` in the text
format, its rows written through psycopg's copy API, each value dumped by the
connection's adapters as a statement's parameter is; no file is written. The chunk's
text is checked as an insert's is before the copy starts, and a value that fails it
fails the load, naming the row by its number in the whole load. ``COPY`` fails at once
with the server's error on a duplicate key or a value its column cannot hold, and the
chunk is rolled back; the load also checks that the server stored every row it was
sent. ``COPY ... FROM STDIN``
needs no setting, no file and no privilege beyond ``INSERT``, so nothing refuses it
that would leave ``INSERT`` statements working: the brand raises no
:exc:`~opus_import.importdb.bulk_load.BulkLoadRefusedError`, and the path is ``INSERT``
statements only in a read-only run or under ``[import] bulk_load = false``, which the
``Bulk load path:`` line says, as it says ``COPY FROM STDIN`` otherwise.

.. _dev_guide_import_db_type_mapping:

The type mapping
~~~~~~~~~~~~~~~~

Each brand maps a schema's ``field_type`` to a type of its own and reads it back, and
neither guesses at a type it does not know. On MySQL, ``_column_clause``, which renders
one column of a definition for
:meth:`~opus_import.importdb.catalog.ImportDBCatalog.create_table`, is where a
``field_type`` becomes a MySQL type, and ``_read_columns``, behind
:meth:`~opus_import.importdb.catalog.ImportDBCatalog.table_info`, is the reverse;
:ref:`dev_guide_table_schemas` lists the mapping, and an unrecognized type raises
:exc:`NotImplementedError` in either direction. On PostgreSQL,
:mod:`~opus_import.importdb.pg_layout.column_types` gives a ``field_type`` its type, and
a ``field_type`` no rule maps is refused as
:exc:`~opus_import.importdb.pg_layout.model.LayoutModelError`; the brand's
``_read_columns`` maps a type back to the ``field_type`` the layout gives it, and raises
:exc:`NotImplementedError` for any other (:ref:`dev_guide_import_db_postgresql`). Since
the layout gives several ``field_type`` values one PostgreSQL type, that reverse is not
the schema's ``field_type`` for each column.

.. _dev_guide_import_db_bundle_descriptors:

opus_import.bundle_descriptors
------------------------------

The bundle descriptors of the command line, resolved into bundle ids. The positional
arguments select bundles and ``--exclude-bundles`` leaves bundles out, and one resolver
serves both, so a descriptor names the same bundles on either side
(:ref:`dev_guide_import_running_selecting_bundles` says what a descriptor may be).
Each descriptor is resolved through ``rms-pdsfile`` as a PDS3 path and then as a PDS4
one, in any case, and must name a bundle or bundleset that exists. What ``rms-pdsfile``
answers must be named in the descriptor, so a missing bundle it answers with its
bundleset is refused; a version the holdings lack is answered with the version
``rms-pdsfile`` has. A descriptor that stands for no bundle id, as an archive or checksum
path does, is refused. A shorthand is replaced by the descriptors it stands for first. A
bundleset stands for its bundles,
less any name containing a dot, and a bundle for itself, each spelled as ``rms-pdsfile``
names it, which is how the bundle registry and the observation tables hold it, so every
comparison with them matches on either database brand.

:func:`~opus_import.bundle_descriptors.yield_import_bundle_ids`
    Yields the bundle ids the positional descriptors name, in import order, each once,
    where it is first named, less the ones
    :func:`~opus_import.bundle_descriptors.excluded_bundle_ids` names. Every bad
    descriptor, selected or excluded, is logged before the run exits, so one invocation
    reports all of them; the exclusions are applied when the invocation acts on
    bundles, even when it names none. A
    New Horizons bundleset's listing is reversed, so its calibrated bundle is yielded
    before its raw one; see :ref:`dev_guide_import_obs_classes` for what that is for and
    what else it reorders.

:func:`~opus_import.bundle_descriptors.excluded_bundle_ids`
    Returns the bundle ids ``--exclude-bundles`` names, resolved as above, and exits the
    run, after logging every bad one, when any of its descriptors names no bundle or
    bundleset. A ``--join`` importer hands the set to the registry's claim, which leaves
    those bundles ``pending``, and an append leaves those it would resume as they are.

:func:`~opus_import.bundle_descriptors.uses_bundles`
    Whether an invocation acts on bundles: it names some, joins the queue, or imports.
    Only such an invocation applies ``--exclude-bundles``.

:func:`~opus_import.bundle_descriptors.validate_descriptors`
    Resolves the positional descriptors and ``--exclude-bundles`` whenever they are
    given, as the two functions above do, logging nothing for good ones, and exits the
    run after logging every bad one. :mod:`opus_import.cli` calls it in every invocation
    that prepares the holdings, as soon as they are prepared and before it opens the
    database, whether or not the invocation acts on bundles, so a mistyped descriptor
    ends ``opus_import_all``'s registration before its erase.

.. _dev_guide_import_db_import_util:

opus_import.import_util
-----------------------

The helpers the steps and the obs classes share. Two of them hold state that outlives a
call and is deliberately never cleared: :class:`~opus_import.import_util.NoDupLogger`'s
record of what it has already said, and
:func:`~opus_import.import_util.cached_tai_from_iso`'s conversion cache.

Types
~~~~~

:data:`~opus_import.import_util.IndexRow`
    One row of a PDS index table, keyed by column name.

:data:`~opus_import.import_util.TableSchema`
    One OPUS table's definition: its columns, in schema order.

:class:`~opus_import.import_util.MultOption`
    One entry of a column's ``mult_options`` list, as a named tuple rather than a
    positional one: ``id``, ``value``, ``label``, ``pin``, ``display``, ``grouping`` and
    ``group_pin``. Building one from the JSON list makes a wrong-length entry raise
    :exc:`TypeError` at the point of construction rather than being mis-assigned later.

:func:`~opus_import.import_util.read_mult_option`
    Builds a :class:`~opus_import.import_util.MultOption` from one ``mult_options``
    entry, and raises :exc:`TypeError` when the entry does not carry exactly seven
    values, when its ``pin`` is not an integer, or when its ``group_pin`` is neither an
    integer nor null. A string such as ``"010"`` is refused rather than converted.

PDS table reading
~~~~~~~~~~~~~~~~~

:func:`~opus_import.import_util.safe_pdstable_read`
    Reads a PDS index table. For PDS3 it delegates to
    :func:`~opus_import.import_util.safe_pdstable_read_pds3`; for PDS4 it reads the file
    as a bare CSV, because the PDS4 index files OPUS reads carry no label, and infers
    each column's type by trying the whole column as integers, then as floats, then as
    stripped strings.

:func:`~opus_import.import_util.safe_pdstable_read_pds3`
    Reads a PDS3 label and table through ``pdstable``, applying whichever
    :data:`~opus_import.instruments.PDSTABLE_REPLACEMENTS` entry matches the file name.
    A :exc:`KeyboardInterrupt` is re-raised; any other exception is logged and returns
    a pair of Nones. A read that produced Python warnings is treated as a failure.

:func:`~opus_import.import_util.safe_column`
    Reads a value from a ``pdstable`` column honoring the companion mask column, which
    is how a PDS "missing" value becomes None. An absent column is None too. With no
    index, a column any of whose mask elements is set reads as None entirely.

:func:`~opus_import.import_util.log_accumulated_warnings`
    Reports the Python warnings collected on the context since the last report, replaces
    the list with a fresh one, and marks the run as having produced bad data.

Table names
~~~~~~~~~~~

:func:`~opus_import.import_util.table_name_obs_mission` and :func:`~opus_import.import_util.table_name_obs_instrument`
    ``obs_mission_<suffix>`` and ``obs_instrument_<id>``, both lowercased. Each asserts
    that the id is in the corresponding :mod:`opus_import.config_data` map, so a typo
    fails immediately rather than producing a table nobody fills.

:func:`~opus_import.import_util.mult_field_name`
    The qualified name of the mult field holding a column's values: the column's
    ``mult_field`` key when its schema entry has one, otherwise ``<table>.<column>`` in
    lower case, such as ``obs_general.planet_id``.

:func:`~opus_import.import_util.encode_target_name` and :func:`~opus_import.import_util.decode_target_name`
    A target name is not a legal SQL identifier, so it is encoded: lowercased, with
    ``/`` becoming three underscores and a space becoming four. The decoder reverses the
    two underscore runs -- **but not the lowercasing**, which is why the display label
    is title-cased afterwards.

:func:`~opus_import.import_util.table_name_for_sfc_target` and :func:`~opus_import.import_util.slug_name_for_sfc_target`
    The two forms a surface geometry target takes: the suffix of its category's name,
    ``obs_surface_geometry__<target>``, and the slug the web application's search
    parameters embed. The slug form carries a warning about
    the front end; see :ref:`dev_guide_import_obs_target_template`.

Schemas
~~~~~~~

:data:`~opus_import.importdb.definition.TABLE_SCHEMA_DIR` and ``DICTIONARY_DATA_DIR``
    The two packaged data directories, as :mod:`importlib.resources` traversables: the
    table schemas, which the database layer defines and reads, and the context tree.
    Every read of a table schema or of the context tree goes through one of them, which
    is what lets an installed OPUS find them without a checkout.

:func:`~opus_import.import_util.table_schema_files`
    The packaged ``table_schemas`` entries whose file name matches a glob, **sorted by
    name**, so that an import run's order does not depend on the file system's directory
    order. They come back as :mod:`importlib.resources` traversables, not paths, which
    is what lets an installed OPUS find them without a checkout.

:func:`~opus_import.import_util.read_schema_for_table`
    Reads and parses one schema, matching the table's name without regard to case. A
    surface geometry body's category reads as the ``obs_surface_geometry_target``
    template with the body filled in: it is the only place the
    ``<TARGET>``/``<SLUGTARGET>`` substitution happens, and the substitution is plain
    text applied before the JSON is parsed. A name with no schema
    file returns None, which is how a bundle ends up with only the tables its instrument
    has columns in.

:func:`~opus_import.import_util.next_table_id`
    Hands out the next observation id, from the bundle's registered range
    (:attr:`~opus_import.context.ImportContext.bundle_ids`): the range's first id, then
    one more each time. ``obs_general`` is the only table that asks. In a pool worker it
    returns a :class:`~opus_import.deferred.LocalId` instead, which the import's process
    rebases onto the real id (:ref:`dev_guide_import_steps_do_import_pool`). A ``MAX_ID``
    column takes its ids from it.

Logging
~~~~~~~

:class:`~opus_import.import_util.NoDupLogger`
    A ``pdslogger`` wrapper that logs each message once. It exists for ``rms-pdsfile``'s
    own warnings, of which an import produces hundreds of thousands. The record of what
    has been said is a **class-level set shared by every instance and never cleared**, so
    a message is logged once per process; it is a set rather than a list because it
    never shrinks and is searched on every call.

:func:`~opus_import.import_util.log_error`, :func:`~opus_import.import_util.log_warning`, :func:`~opus_import.import_util.log_info`, :func:`~opus_import.import_util.log_debug`
    The step modules' spelling of the four levels. Each delegates to the matching
    :class:`~opus_import.context.ImportLog` method, so both spellings are one
    implementation. ``log_error`` is the one that marks the run as having produced bad
    data.

:func:`~opus_import.import_util.log_nonrepeating_error` and :func:`~opus_import.import_util.log_nonrepeating_warning`
    Logged the first time this run produces the message and ignored after that. Neither
    takes formatting arguments, unlike the four above.

:func:`~opus_import.import_util.log_unknown_target_name`
    Reports a ``TARGET_NAME`` the target tables do not describe, naming the file to
    edit.

Miscellaneous
~~~~~~~~~~~~~

:func:`~opus_import.import_util.cached_tai_from_iso`
    An ISO time as seconds past the J2000 epoch, TAI. An index row's times repeat across
    the rows of one observation, so the last 64 conversions are kept.

:func:`~opus_import.import_util.safe_join`
    :func:`os.path.join` with backslashes normalized to forward slashes. PDS file
    specifications are compared as text throughout the pipeline and on the web side, so
    a Windows backslash in one would not match the same path built anywhere else.

API reference
-------------

:doc:`api_opus_import`
