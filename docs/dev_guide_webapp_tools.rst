.. _dev_guide_webapp_tools:

The Shared Machinery: the ``tools`` App
=======================================

:mod:`opus_app.apps.tools` is what every other app shares. It is a Django app so
that its two dictionary models are registered and so that its app configuration has
each database connection prepared as Django opens it, but it routes no URLs and serves
no pages: everything else in it is called from somewhere else.

Each of its modules is covered in full below.

.. list-table::
   :header-rows: 1
   :widths: 34 66

   * - Module
     - Responsibility
   * - :mod:`~opus_app.apps.tools.app_utils`
     - The API-view decorator, the API-call log, the response builders, and the text of
       every error message the API can return.
   * - :mod:`~opus_app.apps.tools.sql_builder`
     - Assembling raw SQL from structure instead of from string concatenation.
   * - :mod:`~opus_app.apps.tools.sql_text`
     - Comparing and sorting a column's text without regard to case, and listing a
       column's distinct values.
   * - :mod:`~opus_app.apps.tools.sql_dialect`
     - The SQL that differs between MySQL and PostgreSQL, one object per brand.
   * - :mod:`~opus_app.apps.tools.icu_regex`
     - A string search's regular expression, written in ICU's syntax, translated to
       PostgreSQL's or refused.
   * - :mod:`~opus_app.apps.tools.apps`
     - The app configuration, which has the brand's dialect prepare each connection.
   * - :mod:`~opus_app.apps.tools.db_utils`
     - Finding a model by table name, the ORM's case-blind text comparisons, and the
       labels behind the mult ids.
   * - :mod:`~opus_app.apps.tools.import_constants`
     - Each worker's copy of the tables only an import changes.
   * - :mod:`~opus_app.apps.tools.file_utils`
     - Lookups against ``obs_files``: an observation's products, its preview images, and
       the browse products the Details tab shows.
   * - :mod:`~opus_app.apps.tools.dictionary`
     - The two data-dictionary tables and the tooltip lookup made against them.
   * - :mod:`~opus_app.apps.tools.file_size`
     - Rendering a byte count the way the cart displays it.
   * - :mod:`~opus_app.apps.tools.opus_middleware`
     - The one OPUS-authored middleware.

.. _dev_guide_webapp_tools_app_utils:

opus_app.apps.tools.app_utils
-----------------------------

Read :func:`~opus_app.apps.tools.app_utils.api_view` first. Every handler that answers
an API call is wrapped in it, and it is what turns an exception into a response, records
the call, and applies the fault-injection knobs. A handler that is a thin private wrapper
around a public one is not decorated itself; the wrapping it gets is its twin's.

:func:`~opus_app.apps.tools.app_utils.api_view`
    The decorator. At **decoration** time it inspects the handler's signature once to
    see whether it wants an ``api_code``. At **call** time it: assigns the call number and
    records the start time; supplies ``api_code`` if the handler declared it; consults the
    injected-fault roll, and runs the handler only if that returned nothing; and then
    handles the outcome as described in :ref:`dev_guide_webapp_errors`.

:exc:`~opus_app.apps.tools.app_utils.Http400Error`
    Raised by a handler when the *request itself* is malformed -- a bad slug, a
    non-numeric limit, an unknown unit. The decorator turns it into an HTTP 400 whose
    body is the OPUS error page. Contrast with :exc:`django.http.Http404`, which means a
    resource named in the URL path does not exist.

Response builders
~~~~~~~~~~~~~~~~~

:func:`~opus_app.apps.tools.app_utils.json_response`
    :func:`json.dumps` with the ``application/json`` content type.

:func:`~opus_app.apps.tools.app_utils.csv_response`
    A CSV attachment, with an optional header row. The filename is given without its
    extension.

:func:`~opus_app.apps.tools.app_utils.wrap_http500_string`
    Wraps a message in the ``<div id="info">`` the 500 body uses. **This is the one place
    in OPUS where an error message becomes raw HTML instead of going through a template,
    so it is also the one place that has to escape.** The 400 and 404 builders render
    through templates, which escape already.

The API-call log
~~~~~~~~~~~~~~~~

:func:`~opus_app.apps.tools.app_utils.enter_api_call`
    Increments the process-global call counter, records the start time, and -- only when
    ``log_api_calls`` is set -- logs the path, the keyword arguments and the query
    string.

:func:`~opus_app.apps.tools.app_utils.exit_api_call`
    Logs the elapsed time and a rendering of the response, truncated to 240 characters,
    with a binary body reported as such rather than dumped. It then applies the
    ``fake_api_delays`` sleep, **after** the log line, so a delayed response is still
    recorded at the time it was produced.

Request helpers
~~~~~~~~~~~~~~~

:func:`~opus_app.apps.tools.app_utils.get_session_id`
    The session key, creating a session if there is none. It also honors a
    ``__sessionid`` query parameter, intended for internal testing -- but **nothing
    restricts it to a test request**, so any caller can name the session a handler will
    read and write. The parameter is returned in the one spelling the cart stores
    (:meth:`~opus_app.apps.tools.sql_dialect.base.SQLDialect.session_key`): as given on MySQL,
    whose collation makes every spelling one key, and on PostgreSQL without trailing
    spaces and with its letters in lower case, since the cart's comparisons there ignore
    case and trailing spaces while its unique key, and ``prune``'s match against Django's
    session table, compare bytes. A key Django issues is already in that spelling.

:func:`~opus_app.apps.tools.app_utils.get_reqno`
    The ``reqno`` a private handler echoes back, or None when it is absent, non-integer
    or negative. Every private handler treats None as a bad request.

Slug and name helpers
~~~~~~~~~~~~~~~~~~~~~

:func:`~opus_app.apps.tools.app_utils.strip_numeric_suffix` and :func:`~opus_app.apps.tools.app_utils.get_numeric_suffix`
    A range field's two endpoints are named by the same slug with a ``1`` or ``2``
    appended; these split the two apart.

:func:`~opus_app.apps.tools.app_utils.cols_to_slug_list`
    A comma-separated slug list, or an empty list.

:func:`~opus_app.apps.tools.app_utils.mult_alias`
    The alias a statement joins the ``mult`` table under for a ``<table>.<column>``
    field: ``mult_`` and the name with its period replaced by an underscore, such as
    ``mult_obs_general_planet_id``. A statement that reads several mult columns joins
    ``mult`` once for each, so each join needs a name of its own.

:func:`~opus_app.apps.tools.app_utils.sort_dictionary`
    A copy with the keys in sorted order, which is what makes a search's hash stable.

:func:`~opus_app.apps.tools.app_utils.download_filename`
    The name of a temporary download: a fixed prefix, a timestamp, the kind of file, one
    random letter, and optionally an OPUS ID. No extension -- the caller adds one.

:func:`~opus_app.apps.tools.app_utils.get_git_version`
    Despite the name, the installed distribution's version. It is shown on the About page
    and is what the templates' ``?version=`` cache-busting suffix is built from.

The error message texts
~~~~~~~~~~~~~~~~~~~~~~~

Each function here returns one message. The ``http400_``, ``http404_`` and
``http500_`` prefix records which status the message is raised with, and each takes
the request -- or a path as a string, where no request is available.

They are here, rather than at the sites that raise them, so that the same fault reads the
same way wherever it is found, and so that changing the wording is one edit.

.. list-table::
   :header-rows: 1
   :widths: 44 56

   * - Function
     - Raised when
   * - :func:`~opus_app.apps.tools.app_utils.http400_bad_or_missing_reqno`
     - A private handler was called without a usable ``reqno``.
   * - :func:`~opus_app.apps.tools.app_utils.http400_missing_opus_id`
     - A handler that needs an OPUS ID was given none.
   * - :func:`~opus_app.apps.tools.app_utils.http400_bad_or_missing_range`
     - The cart's ``range`` argument is missing or malformed.
   * - :func:`~opus_app.apps.tools.app_utils.http400_bad_download`,
       :func:`~opus_app.apps.tools.app_utils.http400_bad_recyclebin`,
       :func:`~opus_app.apps.tools.app_utils.http400_bad_collapse`
     - A boolean-valued argument did not parse as 0 or 1.
   * - :func:`~opus_app.apps.tools.app_utils.http400_bad_limit`,
       :func:`~opus_app.apps.tools.app_utils.http400_bad_startobs`,
       :func:`~opus_app.apps.tools.app_utils.http400_bad_pageno`,
       :func:`~opus_app.apps.tools.app_utils.http400_bad_offset`
     - A paging argument is out of range or is not a number.
   * - :func:`~opus_app.apps.tools.app_utils.http400_search_params_invalid`
     - :func:`~opus_app.apps.search.views.url_to_search_params` could not parse the
       query string at all.
   * - :func:`~opus_app.apps.tools.app_utils.http400_unknown_slug`,
       :func:`~opus_app.apps.tools.app_utils.http400_unknown_units`,
       :func:`~opus_app.apps.tools.app_utils.http400_unknown_category`,
       :func:`~opus_app.apps.tools.app_utils.http400_unknown_download_file_format`
     - The request named a field, a unit, a category or an archive format OPUS does not
       have.
   * - :func:`~opus_app.apps.tools.app_utils.http404_unknown_opus_id`
     - The URL named an observation that does not exist.
   * - :func:`~opus_app.apps.tools.app_utils.http404_unknown_format`
     - A handler was reached with a format it does not produce.
   * - :func:`~opus_app.apps.tools.app_utils.http404_no_request`
     - An internal fault: a handler was called with no usable request.
   * - :func:`~opus_app.apps.tools.app_utils.http500_search_cache_failed`,
       :func:`~opus_app.apps.tools.app_utils.http500_database_error`,
       :func:`~opus_app.apps.tools.app_utils.http500_internal_error`
     - The three server-side failures. All are HTML-wrapped and escaped.
   * - :func:`~opus_app.apps.tools.app_utils.http404_fake_error`,
       :func:`~opus_app.apps.tools.app_utils.http500_fake_error`
     - The injected faults.

.. _dev_guide_webapp_tools_sql_builder:

opus_app.apps.tools.sql_builder
-------------------------------

Most of the OPUS API is served by hand-written SQL rather than by the ORM, for two
reasons the module's own docstring states: the search results live in
``search_results``, which **has no Django model** and is joined as one search's rows in a
derived table (:func:`~opus_app.apps.tools.sql_builder.search_results_source`); and the
queries that join a search to its results are wide joins over the generated ``obs_*``
tables that are far clearer as SQL.

**This module is the one place allowed to turn Python values into SQL text.** Every call
site elsewhere describes the *structure* of its statement and lets this module render it,
which gives three properties uniformly:

**Identifiers are quoted and validated.**
:func:`~opus_app.apps.tools.sql_builder.quote_identifier` rejects anything outside
``[A-Za-z0-9_]`` before handing the name to the dialect's quoting
(:ref:`dev_guide_webapp_tools_sql_dialect`): backticks on MySQL, double quotes on
PostgreSQL. Neither brand's quoting escapes a quote character *inside* a name, so
validation, not quoting, is what closes that hole -- and it matters because several
identifiers are computed at run time: the column names that come out of ``param_info``.

**Values are always parameters.** Anything that is data is rendered as a placeholder and
collected into a parameter list. There are exactly **two** exceptions, and both are
numbers that shape the statement rather than data it operates on, so both are checked
with an ``isinstance`` test against :class:`int` before being rendered literally:
``LIMIT``/``OFFSET``, and the statement time limit given to
:class:`~opus_app.apps.tools.sql_builder.Select`, which MySQL's ``MAX_EXECUTION_TIME``
optimizer hint carries (PostgreSQL renders no hint: its ``statement_timeout`` is set by
the dialect's :meth:`~opus_app.apps.tools.sql_dialect.base.SQLDialect.time_limit`, and
checked there). The hint is a *comment*, and a
server never scans a comment for placeholders; ``LIMIT`` would take a placeholder, but
the driver interpolates client-side and would quote a non-numeric value into
``LIMIT '1'``, so the type check is the actual guarantee.

**Parameters come out in placeholder order.** A statement is rendered in a fixed clause
order and each clause contributes its parameters at the point its placeholders appear, so
a caller cannot get the ordering wrong by appending to the wrong list.

Each construct whose text depends on the database brand is rendered by the dialect of
the connection's brand (:mod:`~opus_app.apps.tools.sql_dialect`); the module docstring
names them. A statement has the same structure, and so the same parameter order, on
every brand. How text compares, and the listing of a column's distinct values, are built
from these expressions in :mod:`~opus_app.apps.tools.sql_text`
(:ref:`dev_guide_webapp_tools_sql_text`).

The shape of it
~~~~~~~~~~~~~~~

.. mermaid::
    :zoom:

    classDiagram
        class Expr {
            <<NamedTuple>>
            +sql
            +params
        }
        class Select {
            +add_column()
            +add_from()
            +add_from_source()
            +add_where()
            +add_group_by()
            +add_selected_group_by()
            +add_order_by()
            +limit()
            +offset()
            +build()
        }
        class FromSource {
            +source
            +joins
            +add_join()
            +append_join()
            +render()
        }
        class Join {
            +kind
            +source
            +on
            +render()
        }
        class Subquery {
            +select
            +alias
            +render()
        }
        class AliasedTable {
            +table
            +alias
            +render()
        }
        class ValueError {
            <<builtin>>
        }
        class SQLIdentifierError

        Select "1" *-- "many" FromSource : FROM
        FromSource "1" *-- "many" Join
        FromSource ..> Subquery : source may be
        FromSource ..> AliasedTable : source may be
        Join ..> Subquery : source may be
        Join ..> AliasedTable : source may be
        Subquery *-- Select
        Select ..> Expr : columns, WHERE, GROUP BY, ORDER BY
        Join ..> Expr : ON
        ValueError <|-- SQLIdentifierError

Reading it in three groups:

**The value.** :class:`~opus_app.apps.tools.sql_builder.Expr` is the whole vocabulary --
a rendered fragment of SQL and the parameters its placeholders consume. Every function in
the expression layer below returns one, and everything a statement is assembled out of is
one.

**The sources.** :class:`~opus_app.apps.tools.sql_builder.FromSource` is one table source
and the joins hanging off it; :class:`~opus_app.apps.tools.sql_builder.Join` is one of
those joins; and a source may be a plain table name, a
:class:`~opus_app.apps.tools.sql_builder.Subquery` -- which holds a whole
:class:`~opus_app.apps.tools.sql_builder.Select` under a mandatory alias -- or an
:class:`~opus_app.apps.tools.sql_builder.AliasedTable`, a table under an alias.
The :class:`~opus_app.apps.tools.sql_builder.Subquery` case is why the diagram is not a
tree: a statement can hold a statement.

**The served observations.** ``obs_general`` is a view of the rows of the import
generation the database serves (:ref:`dev_guide_import_generations`); the child tables
carry no generation. While the database holds rows outside that generation, a statement
that reads a child table's rows outside a search's results -- the empty search's mult
counts and range endpoints of a child's column, the product types and the files of an
OPUS ID or of the empty search -- hangs
:func:`~opus_app.apps.tools.sql_builder.served_observations_join` off the child's
source, an inner join to ``obs_general`` on ``obs_general_id``, so a generation the
database does not serve reaches no response.

Those rows exist from ``--begin-generation`` until the pending generation is switched in
or abandoned, and from the switch until the purge has deleted the rows it retired;
``schema_version`` says so for exactly that long, by a ``pending_generation`` or a
``revertible`` of 1, since the begin records the pending generation before any of its
rows is written and the purge clears ``revertible`` only after the last retired row is
gone (:ref:`dev_guide_import_steps_do_generation`). The row is read for each such
statement (:func:`~opus_app.apps.tools.db_utils.unserved_observations_exist`), once for
the two statements of a child's range endpoints, and the join is hung only while it says
so. Otherwise the join
drops no row and costs every child row a lookup into ``obs_general_rows`` by its primary
key. The answer is never kept from one request to the next: a begin runs while the site
serves, and a stale answer would show the pending generation's child rows.

A statement joined to a search's results needs no join: the search was built from the
view. The autocomplete from every observation takes no join at any time: like the mult
choices, it suggests every stored value, so a value only a pending generation holds is
offered before the switch and one only a retired generation holds until the purge, and
the statement reads the field's table alone, since a join would cost it its way through
the field's index (:func:`~opus_app.apps.tools.sql_text.distinct_values`).

**The statement.** :class:`~opus_app.apps.tools.sql_builder.Select` owns the clause
order. It and :class:`~opus_app.apps.tools.sql_builder.FromSource` are the two mutable
classes here, each accumulating what a caller adds to it.
:exc:`~opus_app.apps.tools.sql_builder.SQLIdentifierError` is raised in one place --
:func:`~opus_app.apps.tools.sql_builder.quote_identifier` -- which every function and
every ``render`` method that emits an identifier calls, so it can surface from anywhere
in the module.

The expression layer
~~~~~~~~~~~~~~~~~~~~

:class:`~opus_app.apps.tools.sql_builder.Expr` is a named tuple of rendered SQL and the
parameters its placeholders consume. Everything below returns one.

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Function
     - Renders
   * - :func:`~opus_app.apps.tools.sql_builder.column`
     - A quoted column, optionally table-qualified.
   * - :func:`~opus_app.apps.tools.sql_builder.value`
     - A placeholder with the value bound. **The only way a value enters a statement.**
   * - :func:`~opus_app.apps.tools.sql_builder.count_star`,
       :func:`~opus_app.apps.tools.sql_builder.count_distinct`,
       :func:`~opus_app.apps.tools.sql_builder.sum_of`,
       :func:`~opus_app.apps.tools.sql_builder.min_of`,
       :func:`~opus_app.apps.tools.sql_builder.max_of`
     - The five aggregates OPUS uses.
   * - :func:`~opus_app.apps.tools.sql_builder.json_extract_first`
     - The first element of a MULTIGROUP column's JSON list of mult ids, which is what
       the field sorts and joins on, since it has no single value.
   * - :func:`~opus_app.apps.tools.sql_builder.angular_separation`
     - The angular distance between a longitude column and a target longitude, mapped
       into 0 to 180 degrees. **This is what makes a search that straddles zero degrees
       work.**
   * - :func:`~opus_app.apps.tools.sql_builder.binary_op`
     - A comparison, restricted to a fixed operator set so it cannot be handed arbitrary
       SQL text. On PostgreSQL it refuses the operators that compare text by pattern,
       ``LIKE``, ``NOT LIKE`` and ``RLIKE``, which the text conditions of
       :mod:`~opus_app.apps.tools.sql_text` render.
   * - :func:`~opus_app.apps.tools.sql_builder.columns_equal`
     - A join condition. It **takes no parameters at all** and raises if either side
       carries one -- which is the property that makes a join condition safe.
   * - :func:`~opus_app.apps.tools.sql_builder.is_null`,
       :func:`~opus_app.apps.tools.sql_builder.in_values`,
       :func:`~opus_app.apps.tools.sql_builder.in_sequence`
     - Null and membership tests. The two membership forms select the same rows; one
       binds a placeholder per value, ``IN (%s,...)``, the other binds the sequence as a
       single parameter: ``IN %s`` on MySQL, whose driver expands it into a list, and
       ``= ANY(%s)`` on PostgreSQL, whose driver binds it as an array.
   * - :func:`~opus_app.apps.tools.sql_builder.parenthesize`,
       :func:`~opus_app.apps.tools.sql_builder.join_exprs`,
       :func:`~opus_app.apps.tools.sql_builder.combine_exprs`
     - Grouping. :func:`~opus_app.apps.tools.sql_builder.join_exprs` adds no parentheses;
       :func:`~opus_app.apps.tools.sql_builder.combine_exprs` parenthesizes each
       operand first.
   * - :func:`~opus_app.apps.tools.sql_builder.between`,
       :func:`~opus_app.apps.tools.sql_builder.sort_order_range`
     - A range test with both bounds as parameters, and the window of a table numbered
       by ``sort_order`` that a page reads.
   * - :func:`~opus_app.apps.tools.sql_builder.row_number`
     - ``ROW_NUMBER() OVER (ORDER BY ...)``, or ``ROW_NUMBER() OVER ()`` given no
       terms. It numbers a search's results as they are stored, and numbers the cart in
       a sort order the same way.

:func:`~opus_app.apps.tools.sql_builder.ascii_comparable` is not an expression but the
value to bind for one: a caller's text, to be compared with an ASCII column. Such a
comparison ignores accents and case, so ``Müller`` finds ``Muller``. The text is folded
to ASCII -- decomposed (NFKD), its combining marks dropped -- and a character that still
has no ASCII form is replaced by ``opus_support.UNSTORED_ASCII_CHARACTER``, DEL, which
the import refuses in an ASCII column, so the comparison finds what it finds for any value
the column does not hold. Each brand needs the folding: MySQL refuses to compare an ASCII
column with text holding any other character, and on PostgreSQL the column holds ASCII
text alone, so an accented letter would equal no stored one. A regular expression is
folded with canonical decomposition alone (NFD, the function's
``compatibility=False``): its accents still go, but a compatibility character
keeps no ASCII form, since that form may be an operator (a full-width ``．`` would become
``.``, which matches any character); it becomes DEL and matches only itself. Every
lookup by a caller's OPUS ID binds it this way, and a string search does for a column
:func:`~opus_app.apps.tools.db_utils.is_ascii_column` names
(:ref:`dev_guide_database_schema`). The folding is the same on both brands, and so is
what the comparison then ignores: case, and in an equality trailing spaces. On MySQL the
column's ``ascii_general_ci`` collation ignores them; on PostgreSQL the text conditions
of :mod:`~opus_app.apps.tools.sql_text` compare both sides in upper case, and drop the
caller's trailing spaces from an equality. Code that pairs a value read from such a
column with the caller's text it was found by keys both with
:func:`~opus_app.apps.tools.sql_builder.ascii_collation_key`, the folded text without
its trailing spaces and in lower case, which two strings share exactly when an ASCII
column calls their folded forms equal on either brand.

The statement layer
~~~~~~~~~~~~~~~~~~~

:class:`~opus_app.apps.tools.sql_builder.Select`
    A SELECT assembled from its parts, rendered in a fixed clause order: columns, FROM
    with its joins, WHERE, GROUP BY, ORDER BY, LIMIT/OFFSET.
    :meth:`~opus_app.apps.tools.sql_builder.Select.add_from` returns the
    :class:`~opus_app.apps.tools.sql_builder.FromSource` rather than the statement, so
    that joins hang off the right source; everything else returns the statement for
    chaining. :meth:`~opus_app.apps.tools.sql_builder.Select.build` returns the SQL and
    its parameters.
    :meth:`~opus_app.apps.tools.sql_builder.Select.add_selected_group_by` names a
    selected column that holds one value in each group: MySQL reads it ungrouped, and
    PostgreSQL, which refuses a column it cannot prove has one value per group, groups
    by it after the other terms. Every ``ORDER BY`` term puts NULL first in ascending
    order and last in descending order on both brands
    (:meth:`~opus_app.apps.tools.sql_dialect.base.SQLDialect.order_direction`).

:class:`~opus_app.apps.tools.sql_builder.FromSource` and :class:`~opus_app.apps.tools.sql_builder.Join`
    One table source and the joins hanging off it. A statement may have more than one
    source, rendered comma-separated -- and **the comma binds more loosely than JOIN**,
    which is what the cart's download summary and the queries that join a search to its
    results rely on. :meth:`~opus_app.apps.tools.sql_builder.FromSource.add_join` builds
    a join from its kind, source and condition;
    :meth:`~opus_app.apps.tools.sql_builder.FromSource.append_join` appends one built
    elsewhere, such as by :func:`~opus_app.apps.tools.sql_builder.mult_join`.

:class:`~opus_app.apps.tools.sql_builder.AliasedTable`
    A table joined under an alias, rendered ``<table> AS <alias>``: ``mult`` under a
    column's alias, and ``obs_surface_geometry_target`` under a surface geometry
    category's name.

:func:`~opus_app.apps.tools.sql_builder.exists`
    ``EXISTS (SELECT 1 FROM <source> WHERE <condition>)``, the form a condition on a
    table holding several rows of one observation takes, so that the observation is not
    repeated once for each row a join would match.

:func:`~opus_app.apps.tools.sql_builder.list_contains_any`
    Whether a MULTIGROUP column's list holds any of some mult ids: an
    :func:`~opus_app.apps.tools.sql_builder.exists` on the column's junction table,
    ``EXISTS (SELECT 1 FROM <junction> WHERE <junction>.obs_general_id = obs_general.id
    AND <junction>.mult_id IN (%s, ...))``, with the ids bound as integers. The junction
    table, ``<table>_<column>``, holds one row per id of each observation's list
    (:ref:`dev_guide_database_schema_junction_tables`), so the test reads its primary
    key.

:func:`~opus_app.apps.tools.sql_builder.scalar_subquery`
    A :class:`~opus_app.apps.tools.sql_builder.Select` of one column and at most one row
    as a value, ``(SELECT ...)``, which may name the outer statement's tables.

:func:`~opus_app.apps.tools.sql_builder.mult_join`
    The join that reads one mult column's labels:
    ``LEFT JOIN mult AS <alias> ON <alias>.field_id = %s AND <alias>.id = <column>``,
    with the field's ``mult_field`` id as the parameter. The ``mult`` table holds every
    field's values, so a statement joins it once for each mult column it reads, each
    time under the column's alias
    (:func:`~opus_app.apps.tools.app_utils.mult_alias`), and each join reads ``mult``
    through its primary key.

:class:`~opus_app.apps.tools.sql_builder.Subquery`
    A :class:`~opus_app.apps.tools.sql_builder.Select` used as a table source, under a
    mandatory alias.

:func:`~opus_app.apps.tools.sql_builder.search_results_source`
    One search's rows of ``search_results`` as a
    :class:`~opus_app.apps.tools.sql_builder.Subquery`: ``(SELECT obs_general_id AS id,
    sort_order FROM search_results WHERE search_id = %s)`` under
    :data:`~opus_app.apps.tools.sql_builder.SEARCH_RESULTS_ALIAS`. The server merges a
    derived table this simple into the statement that names it, so a join on ``id``
    reads the table's ``(search_id, obs_general_id)`` key and a range of ``sort_order``
    its primary key.

:exc:`~opus_app.apps.tools.sql_builder.SQLIdentifierError`
    Raised when a name about to be used as an identifier is unsafe.

The module-level functions that render whole statements are
:func:`~opus_app.apps.tools.sql_builder.delete_from`,
:func:`~opus_app.apps.tools.sql_builder.delete_joined`,
:func:`~opus_app.apps.tools.sql_builder.insert_into_select` (which stores a search's
results in ``search_results``),
:func:`~opus_app.apps.tools.sql_builder.replace_into_values`,
:func:`~opus_app.apps.tools.sql_builder.replace_into_select` and
:func:`~opus_app.apps.tools.sql_builder.update`.

Two invariants in that list are deliberate. **A WHERE clause is required** by
:func:`~opus_app.apps.tools.sql_builder.delete_from` and
:func:`~opus_app.apps.tools.sql_builder.update`: there is no call site that empties a
table, and making it optional would let a caller emit one by leaving an argument out.
And the cart's writes replace a row rather than deleting it and inserting another,
because the cart table's unique key over the session and the observation turns a
concurrent second write into a replacement instead of a duplicate. The replacing write
is ``REPLACE INTO`` on MySQL, which finds the conflicting row through every unique key
of the table, and ``INSERT ... ON CONFLICT (<key>) DO UPDATE`` on PostgreSQL, which
names the key: a caller passes it as ``unique_key``, and PostgreSQL's form refuses a
call that names none. On PostgreSQL the replaced row keeps the columns the statement
does not write, such as an auto-increment id, and the rows a
:func:`~opus_app.apps.tools.sql_builder.replace_into_select` selects must not hold one
key twice. :func:`~opus_app.apps.tools.sql_builder.delete_joined` deletes the rows of a
table that a join selects: on MySQL with the multi-table ``DELETE``, and on PostgreSQL by
the row ids (``ctid``) a subquery over the join selects.

.. _dev_guide_webapp_tools_sql_text:

opus_app.apps.tools.sql_text
----------------------------

:mod:`~opus_app.apps.tools.sql_text` builds, from the expressions of
:mod:`~opus_app.apps.tools.sql_builder`, the SQL whose text depends on the brand more
than any other: how a caller's text compares with a column's, how a column's text sorts,
and the listing of a column's distinct values. A comparison ignores case, and on a
string-search column that is not ASCII accents too. On MySQL the column's collation does
both; on PostgreSQL the dialect compares through ``upper()`` and folds a caller's text
toward ASCII. Each function renders through the dialect of the connection's brand
(:ref:`dev_guide_webapp_tools_sql_dialect`).

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Function
     - Renders
   * - :func:`~opus_app.apps.tools.sql_text.text_equals`,
       :func:`~opus_app.apps.tools.sql_text.text_in`,
       :func:`~opus_app.apps.tools.sql_text.text_like`,
       :func:`~opus_app.apps.tools.sql_text.regex_match`
     - The conditions comparing a caller's text with an ASCII or string-search column,
       each ignoring case: equality; membership, for an ASCII column; and a ``LIKE``
       pattern or a regular expression, for a string-search column. On MySQL they are
       ``=``, ``IN``, ``LIKE`` and ``RLIKE``, and the column's collation ignores case. On
       PostgreSQL they are ``upper(<column>) = upper(%s COLLATE "C")``,
       ``upper(<column>) = ANY(%s)`` with the texts bound in upper case,
       ``upper(<column>) LIKE upper(%s COLLATE "C")`` and ``<column> ~* %s``: the
       caller's text takes the column's collation, so that ``upper()`` changes ASCII
       letters alone whatever the database's default collation is, and the regular
       expression is the dialect's translation of the caller's
       (:ref:`dev_guide_webapp_tools_icu_regex`).
   * - :func:`~opus_app.apps.tools.sql_text.text_form`
     - A column that is neither an ASCII nor a string-search column, as text, which the
       conditions above take as they take a string-search column: the column itself on
       MySQL, which converts a number, a JSON value or a mult field's column to text
       where it compares it with text, and ``CAST(<column> AS text) COLLATE "C"`` on
       PostgreSQL. A string search on such a column compares its text form.
   * - :func:`~opus_app.apps.tools.sql_text.text_sort_keys`
     - The ``ORDER BY`` terms that sort an ASCII or string-search column without regard
       to case. An ASCII column sorts in the same order on both brands, a letter by its
       upper case and every other character by its code: on MySQL by the column alone,
       whose ``ascii_general_ci`` collation weighs it so, and on PostgreSQL by
       ``upper(<column>)`` and then the column, since the column's byte order alone would
       put every lower-case letter after every upper-case one. A string-search column that
       is not ASCII sorts on MySQL by its ``utf8mb4_0900_ai_ci`` collation, which puts
       punctuation, symbols and digits in an order of its own, and on PostgreSQL in the
       ASCII order above, so the two brands' orders differ where two values first differ
       in such a character.

:func:`~opus_app.apps.tools.sql_text.search_comparable` is the value to bind for a
string-search column that is not ASCII. A string search compares such a column without
regard to case or accents, and in an equality takes some letters outside ASCII for ASCII
letters: ``ø`` for ``o``, ``æ`` for ``ae``, ``ß`` for ``ss``. A ``LIKE`` pattern is
compared one character with one character, so in a pattern a character stands only for a
single ASCII character: ``ü`` for ``u`` and ``ø`` for ``o``, but ``ß`` and ``æ`` for
none. On MySQL the value is the caller's text unchanged, since the column's
``utf8mb4_0900_ai_ci`` collation makes these comparisons itself, on the stored value
too. On PostgreSQL the column is ``COLLATE "C"``
(:ref:`the application layout <dev_guide_import_db_pg_layout>`), and the text is folded
to ASCII: for equality a character is decomposed by compatibility and its combining marks
dropped, and what remains outside ASCII becomes the ASCII letters it is taken for
(``ø`` as ``o``, ``æ`` as ``ae``) or else its case folding (``ß`` as ``ss``); for a
``LIKE`` pattern a character keeps an ASCII form only when that form is a single
character. A character with no ASCII form becomes the replacement character, U+FFFD,
which matches a stored value only where the value holds U+FFFD itself. A NUL in the caller's text is ignored in an equality with
such a column, and in any other comparison of a caller's text matches no stored value,
on both brands: on MySQL the column's collation ignores it in that equality and no stored
value holds one, and on PostgreSQL, whose text cannot hold a NUL, the folding drops it
from that equality and every other comparison binds it as the replacement character,
which a cart's session key then holds in its place. The stored value is not folded on
PostgreSQL, so in every search but ``regex``, whose text is not folded, the caller's text
meets a stored character outside ASCII only where that character is U+FFFD. A value
holding any other is never found by ``matches``, is found by ``contains``, ``begins`` and
``ends`` only through a part of it that is ASCII, and is kept by ``excludes`` unless
such a part holds the text (:ref:`dev_guide_database_schema_strings`).
:meth:`PostgreSQLDialect.search_comparable
<opus_app.apps.tools.sql_dialect.postgresql.PostgreSQLDialect.search_comparable>` states
the rules in full.

:func:`~opus_app.apps.tools.sql_text.distinct_values` lists a column's distinct values,
sorted, for a string field's autocomplete (:ref:`dev_guide_webapp_search`). On MySQL it
is ``SELECT DISTINCT <column> ... ORDER BY <column> LIMIT <limit>`` with the
``MAX_EXECUTION_TIME`` hint, and MySQL reads the distinct values by skipping through the
column's index. On PostgreSQL its shape depends on the column and the match. A text
column's values come in the order of
:func:`~opus_app.apps.tools.sql_text.text_sort_keys`: over a join, or from a table no
index of which leads with ``upper(<column>)``, or with a match that may tell apart
spellings ``upper()`` finds equal (a ``regex`` with a flag group that turns off ``i``,
such as a leading ``(?-i)``), from ``SELECT DISTINCT ON (upper(<column>))``, which reads every row the
conditions and the match leave; over one table with such an index, with no match or a
prefix, from a recursive statement that steps through the ``upper(<column>)`` index
from one distinct value to the next, so it costs one index probe for each value it
returns. It numbers its steps, stops after as many steps as values were asked for, and
returns the values ordered by their step. Its first step asks for ``upper(<column>)
IS NOT NULL``, a bound the index seeks to, so a column with many NULL rows costs it no
more than one without. Over one table with a match that is not a prefix and that
ignores case, such as the default "contains", the same statement steps through the column's
distinct values, counting those that meet the match, and keeps them in the order it
stepped. It stops once it has found as many as were asked for, or after a fixed number
of steps; when that cap cuts the stepping off first, the statement's other branch, the
``SELECT DISTINCT ON``, gives the values instead. Each branch is gated by a condition
PostgreSQL evaluates once, so only one of them reads rows. Each step is one index probe,
and one read of the row it finds, whether or not the value meets the match, so the
statement costs as many probes as there are values in index order up to the last one it
returns: few for a match met early in that order, every value up to the cap for one met
rarely or not at all. A column with fewer distinct values than the cap is listed in at
most as many probes as it has values, however many rows hold them; a column with more
pays for the capped stepping before its rows are read, unless the match was met often
enough first. Whether such an index exists is the catalog's answer,
:meth:`~opus_app.apps.tools.sql_dialect.base.SQLDialect.column_leads_upper_index`,
asked once per database, table and column for the life of the process: a valid, whole-table
B-tree index whose first key is ``upper(<column>)``, ascending, in the column's
collation, with NULL where the statement's ``ORDER BY`` puts it. A view, and a column
with no such index, get the ``SELECT DISTINCT ON``, which is never wrong, only slower
where an index would serve. MySQL is asked nothing. Another column's come from a plain ``SELECT
DISTINCT`` in its type's order; when its model field is text
(:func:`~opus_app.apps.tools.db_utils.is_text_column`) -- a mult field's column, which
PostgreSQL holds as an integer -- the statement selects and sorts the column's text form,
so that on both brands its values are the ids' digits as strings, sorted as text. The
caller sets
PostgreSQL's time limit with the dialect's
:meth:`~opus_app.apps.tools.sql_dialect.base.SQLDialect.time_limit`.

.. _dev_guide_webapp_tools_sql_dialect:

opus_app.apps.tools.sql_dialect
-------------------------------

The web application runs on MySQL or on PostgreSQL, whichever ``[database] brand``
names, and **everything in its SQL that differs between the two is asked of one
object**, the brand's dialect: a
:class:`~opus_app.apps.tools.sql_dialect.mysql.MySQLDialect` or a
:class:`~opus_app.apps.tools.sql_dialect.postgresql.PostgreSQLDialect`.
:func:`~opus_app.apps.tools.sql_dialect.current` returns the dialect of Django's default
connection, chosen by the connection's vendor without connecting to the server, so it is
cheap to call while a statement is being assembled. No other code asks which brand it
runs on: :mod:`~opus_app.apps.tools.sql_builder` and
:mod:`~opus_app.apps.tools.sql_text` render every brand-specific construct through the
dialect, and a caller that needs a brand-specific behavior -- a statement's time limit,
a transaction's lock wait, the time a row is stamped with -- asks the dialect for it.

The package's modules divide the work.
:class:`~opus_app.apps.tools.sql_dialect.base.SQLDialect`, in
:mod:`opus_app.apps.tools.sql_dialect.base` with the constants the brands share,
declares the whole of what differs; :mod:`opus_app.apps.tools.sql_dialect.mysql` and
:mod:`opus_app.apps.tools.sql_dialect.postgresql` hold each brand's class, which
documents the brand's forms; and :mod:`opus_app.apps.tools.sql_dialect.folding` holds
the folding of a caller's text toward ASCII, which
:func:`~opus_app.apps.tools.sql_builder.ascii_comparable` and the PostgreSQL dialect's
:meth:`~opus_app.apps.tools.sql_dialect.postgresql.PostgreSQLDialect.search_comparable`
use, and the reading of a ``real`` described below. The package itself names what
callers use.

A dialect formats no caller's data into SQL. Names reach it validated by
:func:`~opus_app.apps.tools.sql_builder.quote_identifier` and text reaches it already
rendered; what it renders literally is a time limit, a lock wait limit or a row limit,
each checked to be an :class:`int` that is not a :class:`bool` and is in the range the
server takes, since PostgreSQL's ``SET`` takes no parameter, and a table name it asks
the catalog about as a string literal, checked to be an identifier.

**Constructs of one brand alone.** MySQL's optimizer hints have no PostgreSQL form, so
the PostgreSQL dialect drops them: ``STRAIGHT_JOIN`` is a plain inner join, which selects
the same rows, and ``IGNORE INDEX FOR GROUP BY`` and ``MAX_EXECUTION_TIME`` render
nothing. Where MySQL has a statement of its own -- ``REPLACE INTO``, the multi-table
``DELETE``, ``DELETE ... LIMIT`` -- the PostgreSQL dialect reaches the same rows through
standard SQL. NULL sorts first in ascending order and last in descending order on both
brands: MySQL sorts it there, and the PostgreSQL dialect's ``ORDER BY`` terms carry
``NULLS FIRST`` or ``NULLS LAST``. The unit suite pins each dialect's text
(:ref:`dev_guide_testing`).

**Text compares without regard to case.** An ASCII column ignores case and, in an
equality, trailing spaces, and a string-search column that is not ASCII ignores case and
accents. On MySQL each column's collation gives this: ``ascii_general_ci`` for an ASCII
column and ``utf8mb4_0900_ai_ci`` for a string-search column that is not ASCII. On
PostgreSQL every such column is ``COLLATE "C"`` and has its index on ``upper(column)``,
and an ASCII column holds ASCII text alone with no trailing space
(:ref:`the application layout <dev_guide_import_db_pg_layout>`), so the
dialect compares through ``upper()`` on both sides, giving the caller's text
``COLLATE "C"`` so that the database's default collation plays no part, sorts by
``upper(column)`` before the column, runs a regular expression with ``~*`` after
translating it (:ref:`dev_guide_webapp_tools_icu_regex`), and folds a caller's text for
a column that is not ASCII (:func:`~opus_app.apps.tools.sql_text.search_comparable`).
``upper()`` and ``~*`` under ``"C"`` fold the case of ASCII letters alone, and the stored
value is not folded, so in a string-search column that is not ASCII a stored letter
outside ASCII keeps its accent and its case on PostgreSQL
(:ref:`dev_guide_database_schema_strings`). A number, a JSON value or a mult field's column is matched through its text
(:meth:`~opus_app.apps.tools.sql_dialect.base.SQLDialect.text_form`): on MySQL the column
itself, which the server converts to text where it compares it with text, and on
PostgreSQL ``CAST(<column> AS text)``.

**Time limits and lock waits.**
:meth:`~opus_app.apps.tools.sql_dialect.base.SQLDialect.time_limit` is a context that
limits how long its statements may run: on MySQL it does nothing, since a ``SELECT``'s
hint carries the limit there and the server stops a regular expression's match at its
``regexp_time_limit``, and on PostgreSQL it runs them in an atomic block that sets
``statement_timeout`` with ``SET LOCAL``. The string choices' statements run in it, and
so do the statement that stores a regular-expression search's results and the server's
check of a pattern (:ref:`dev_guide_webapp_search_cache`).
:meth:`~opus_app.apps.tools.sql_dialect.base.SQLDialect.lock_wait_limit` returns a
:class:`~opus_app.apps.tools.sql_dialect.base.LockWaitLimit`: the caller runs its
statements in the limit's
:meth:`~opus_app.apps.tools.sql_dialect.base.LockWaitLimit.transaction` and calls its
:meth:`~opus_app.apps.tools.sql_dialect.base.LockWaitLimit.restore` once the
transaction has ended, however it ended. On MySQL the session's
``innodb_lock_wait_timeout`` is read and set to the limit before the transaction, and
the restore sets it back; on PostgreSQL the transaction runs ``SET LOCAL lock_timeout``,
and the restore does nothing. Each PostgreSQL setting ends with its context even inside
an outer transaction, where the atomic block is a savepoint that would keep a ``SET
LOCAL`` on release: there the setting's value is read first and set back as the context
ends.

**Planner statistics.**
:meth:`~opus_app.apps.tools.sql_dialect.base.SQLDialect.refresh_planner_statistics`
has the server's planner learn a column's values afresh after many rows were written,
and never raises a database error. MySQL is sent nothing: InnoDB estimates a key's rows
from the index as it plans. PostgreSQL plans from what ``ANALYZE`` last sampled, so the
dialect runs ``ANALYZE <table> (<column>)`` in a transaction whose ``lock_timeout`` is a
fraction of a second. Another ``ANALYZE`` or a vacuum of the table holds the lock it
needs, and a session that waits for ``deadlock_timeout`` on an autovacuum worker makes
the worker cancel itself, so a refresh that cannot have the lock at once is skipped and
logged at debug level; any other error is logged as an error. A role the server does not
allow to analyze the table, which on PostgreSQL 16 is any role but the table's owner,
the database's owner or a superuser, gets the warning ``permission denied to analyze
"<table>", skipping it``: the statement succeeds and analyzes nothing. The permission is
checked before the lock is asked for, so such a role never waits.

**Errors.** A dialect recognizes the brand's errors: a statement out of time, a lock wait
that timed out, a deadlock the server broke, and a statement naming a missing table.
MySQL's driver puts an error number first in the exception's arguments
(:data:`~opus_app.apps.tools.sql_dialect.base.MYSQL_EXECUTION_TIME_EXCEEDED`,
:data:`~opus_app.apps.tools.sql_dialect.base.MYSQL_LOCK_WAIT_TIMEOUT`,
:data:`~opus_app.apps.tools.sql_dialect.base.MYSQL_DEADLOCK`,
:data:`~opus_app.apps.tools.sql_dialect.base.MYSQL_TABLE_NOT_EXISTS`); on PostgreSQL, Django
raises its own exception from psycopg's, which carries a SQLSTATE
(:data:`~opus_app.apps.tools.sql_dialect.base.POSTGRESQL_QUERY_CANCELED`,
:data:`~opus_app.apps.tools.sql_dialect.base.POSTGRESQL_LOCK_NOT_AVAILABLE`,
:data:`~opus_app.apps.tools.sql_dialect.base.POSTGRESQL_DEADLOCK_DETECTED`,
:data:`~opus_app.apps.tools.sql_dialect.base.POSTGRESQL_UNDEFINED_TABLE`).

**Each connection is prepared** as Django opens it
(:meth:`~opus_app.apps.tools.sql_dialect.base.SQLDialect.prepare_connection`, called from
:ref:`dev_guide_webapp_tools_apps`). The application reads a single-precision value
rounded to six significant digits on both brands, while a search compares the stored
value. A MySQL connection is left as it is, since MySQL sends a ``FLOAT`` to its client
rounded that way. A PostgreSQL connection is given a loader that rounds a ``real`` the
same way (:func:`~opus_support.postgresql.mysql_float`), since PostgreSQL sends as many
digits as name the stored value. psycopg is imported there alone, so an installation that serves
from MySQL needs no ``postgresql`` extra.

.. _dev_guide_webapp_tools_icu_regex:

opus_app.apps.tools.icu_regex
-----------------------------

A string search's regular expression is written in the syntax of ICU. On MySQL,
``RLIKE`` runs ICU's own engine, so the MySQL dialect passes the pattern on unchanged. On
PostgreSQL, ``~*`` runs PostgreSQL's engine, which reads many of the same characters
differently -- ``\b`` is a backspace there and a word boundary in ICU -- so
:func:`~opus_app.apps.tools.icu_regex.to_postgresql` translates a pattern construct by
construct, from a whitelist of the constructs whose PostgreSQL form selects the same
values, and raises :exc:`~opus_app.apps.tools.icu_regex.UnsupportedPatternError` for any
other. A pattern MySQL runs can therefore be refused on PostgreSQL. The translation is
for a case-insensitive comparison, PostgreSQL's ``~*``, of a column holding ASCII text
alone. **The module docstring is the authority** on what is
translated, what is passed through as it is, and what is refused. Among the refusals is
a pattern naming a character outside ASCII whose case mapping reaches ASCII
(:data:`~opus_app.apps.tools.icu_regex.ASCII_FOLDING_CHARACTERS`): ICU folds the case of
whole strings, so ``ß`` matches ``ss``, where ``~*`` on a ``COLLATE "C"`` column folds
ASCII letters alone.

The PostgreSQL dialect's
:meth:`~opus_app.apps.tools.sql_dialect.postgresql.PostgreSQLDialect.regular_expression` calls it,
after folding a pattern for an ASCII column as a search folds it; the MySQL dialect's
returns the pattern unchanged. A refused pattern is the caller's invalid pattern, as one
the server will not compile is (:ref:`dev_guide_webapp_search`).

.. _dev_guide_webapp_tools_apps:

opus_app.apps.tools.apps
------------------------

:class:`~opus_app.apps.tools.apps.ToolsConfig` is the ``tools`` app's configuration. Its
:meth:`~opus_app.apps.tools.apps.ToolsConfig.ready` connects
:func:`~opus_app.apps.tools.apps.prepare_connection` to Django's ``connection_created``
signal, so the dialect of each connection's own vendor prepares the connection as Django
opens it.

.. _dev_guide_webapp_tools_db_utils:

opus_app.apps.tools.db_utils
----------------------------

Model lookup by category name, the ORM's case-blind text comparisons, and the labels
behind the mult ids.

:func:`~opus_app.apps.tools.db_utils.table_model_from_name`
    ``obs_pds`` becomes ``ObsPds``, looked up in the ``search`` app. The return has no
    static type, because the class depends on the name.

:func:`~opus_app.apps.tools.db_utils.resolve_category`
    Where a ``param_info`` category's rows are, as a
    :class:`~opus_app.apps.tools.db_utils.ResolvedCategory`: the table's model, the table,
    the alias a statement names the table by, which is the category's name, and the
    surface geometry body's id the rows hold, or None. A category whose ``table_names``
    row names a ``physical_table`` -- every surface geometry category -- is that table
    under the category's name, with the row's ``target_name``; any other is the table of
    its name. Every view that reads a category as a source, a join or a model resolves it
    here; :meth:`~opus_app.apps.tools.db_utils.ResolvedCategory.restrict` adds a body's
    condition to a statement that reads the category. The ``table_names`` rows come from
    the worker's copy (:mod:`~opus_app.apps.tools.import_constants`).

:func:`~opus_app.apps.tools.db_utils.is_ascii_column`
    Whether a table's column holds ASCII, which its generated model says by naming
    :data:`~opus_support.collation.ASCII_COLLATION`, the collation such a column has on
    MySQL, as the field's ``db_collation``. The models serve both brands; on PostgreSQL
    the same column is ``COLLATE "C"``
    (:ref:`the application layout <dev_guide_import_db_pg_layout>`).

:func:`~opus_app.apps.tools.db_utils.is_text_search_column`
    Whether a column compares and sorts without regard to case: a ``STRING`` field's
    column, or an ASCII column of a field with no form type. Those are the columns a
    statement compares through the text conditions of
    :mod:`~opus_app.apps.tools.sql_text`, and sorts by
    :func:`~opus_app.apps.tools.sql_text.text_sort_keys`; a string search compares any
    other column through its text form (:func:`~opus_app.apps.tools.sql_text.text_form`).

:func:`~opus_app.apps.tools.db_utils.is_text_column`
    Whether a table's column holds text, as its generated model declares: a
    ``CharField`` or a ``TextField``. A mult field's column the model declares as text
    holds the mult ids as digits, and the choices read from it are strings on both
    brands.

:func:`~opus_app.apps.tools.db_utils.text_equal_filter`, :func:`~opus_app.apps.tools.db_utils.text_in_filter` and :func:`~opus_app.apps.tools.db_utils.text_order`
    The ORM's forms of :func:`~opus_app.apps.tools.sql_text.text_equals`,
    :func:`~opus_app.apps.tools.sql_text.text_in` and
    :func:`~opus_app.apps.tools.sql_text.text_sort_keys`, for an ASCII column a
    queryset filters or sorts, such as an OPUS ID or a session key. On MySQL they are a
    plain filter and the field's name, since the column's collation ignores case. On
    PostgreSQL they compare ``UPPER(<column>)`` with the caller's text in upper case and
    without its trailing spaces, and sort by ``UPPER(<column>)`` and then the column.

:func:`~opus_app.apps.tools.db_utils.query_table_for_opus_id`
    One category's rows for one observation, filtering on ``opus_id`` for
    ``obs_general``, which holds it, and on ``obs_general``'s ``opus_id`` through the
    ``obs_general`` relation for every other table, and for a surface geometry body's
    category on the body's id as well.

:func:`~opus_app.apps.tools.db_utils.targets_for_opus_id` and :func:`~opus_app.apps.tools.db_utils.observation_has_body`
    The surface geometry bodies one observation has rows of, in one query, which answers
    for every body's category at once; the second asks it once per table and answers
    for one body's category from the result.

:func:`~opus_app.apps.tools.db_utils.lookup_pretty_value_for_mult` and :func:`~opus_app.apps.tools.db_utils.lookup_pretty_value_for_mult_list`
    A mult column stores the id of a ``mult`` row, so displaying it means a second
    lookup, which reads the worker's copy of the field's ``mult`` rows from
    :mod:`~opus_app.apps.tools.import_constants`. The field's absent value, whose stored
    value is the empty string, is reported as nothing unless the caller asks for its
    label.

:func:`~opus_app.apps.tools.db_utils.unserved_observations_exist`
    Whether the database holds observation rows outside the generation it serves, read
    from ``schema_version`` on every call: true while ``pending_generation`` is set or
    ``revertible`` is 1, false otherwise and when the table or its row is absent, which
    the dialect tells from the error a missing table raises
    (:meth:`~opus_app.apps.tools.sql_dialect.base.SQLDialect.is_missing_table_error`). It
    decides whether a statement joins the served observations
    (:ref:`dev_guide_webapp_tools_sql_builder`).

:func:`~opus_app.apps.tools.db_utils.is_lock_timeout_error` and :func:`~opus_app.apps.tools.db_utils.is_deadlock_error`
    Whether a database exception is a lock wait that timed out -- how a request learns
    that it waited too long for another request storing the same search's results --
    or a deadlock the server broke, after which a search's registration tries its
    insert once more. Each asks the dialect (:ref:`dev_guide_webapp_tools_sql_dialect`),
    which recognizes MySQL's error number or PostgreSQL's SQLSTATE.

.. _dev_guide_webapp_tools_import_constants:

opus_app.apps.tools.import_constants
------------------------------------

The ``table_names``, ``partables``, ``mult_field`` and ``mult`` tables hold the same rows
from one import to the next, so each worker process reads them on first use and answers
from memory after that: ``table_names``, ``partables`` and ``mult_field`` whole, and
``mult`` one field at a time. **Nothing here notices an import**: the deploy restarts the
workers after one (:ref:`dev_guide_webapp_caching`). A copy is built in full before it is
stored, so a thread never sees part of one; two threads that miss at once each read the
table, and one of the two equal copies is kept.

:func:`~opus_app.apps.tools.import_constants.table_names`, :func:`~opus_app.apps.tools.import_constants.displayed_table_names`, :func:`~opus_app.apps.tools.import_constants.get_table_name` and :func:`~opus_app.apps.tools.import_constants.partables`
    The rows, shared by every request in the process. A caller that sets an attribute
    on a row, as the menu does, copies it first.

:func:`~opus_app.apps.tools.import_constants.mult_field_id`
    The ``mult_field`` id of a field, by its ``<table>.<column>`` name, read from a copy
    of ``mult_field`` taken whole on first use. A name ``mult_field`` lacks raises
    :exc:`LookupError`.

:func:`~opus_app.apps.tools.import_constants.mult_table`
    One mult field's ``mult`` rows, as a
    :class:`~opus_app.apps.tools.import_constants.MultTable`, keyed by the field's
    ``<table>.<column>`` name: its rows by id, each a
    :class:`~opus_app.apps.tools.import_constants.MultRow` carrying ``id``, ``value``,
    ``label`` and ``disp_rank``, for showing a stored id as its label and for ordering
    the field's values; and its ids by label and by value, for turning a search's mult
    selection into ids. The absent value, stored as the empty string, is never a key by
    its value, and :attr:`~opus_app.apps.tools.import_constants.MultRow.is_absent` tells
    it apart. :meth:`~opus_app.apps.tools.import_constants.MultTable.ids_for` answers
    what the query ``label IN (...) OR value IN (...)`` over the field's rows answered,
    and asks the server instead when a name finds nothing or when the field holds a name
    that is not printable ASCII.

:func:`opus_support.collation.collation_key`
    **The server compares strings without regard to case or accent**
    (``utf8mb4_0900_ai_ci`` on MySQL, and on PostgreSQL the case- and accent-insensitive
    ICU collation of :ref:`the application layout
    <dev_guide_import_db_pg_layout>`), and the public API relies on it:
    ``planet=saturn`` finds the row labeled ``Saturn``. Every lookup here by a string
    compares the strings' keys. **The key is the collation only for printable ASCII**:
    it folds case and accents but does not ignore what the collation ignores, such as a
    soft hyphen or a control character, and it maps some characters onto others the
    collation keeps apart (``¨`` onto a space). Strings that are printable ASCII
    (:func:`~opus_app.apps.tools.import_constants.collates_as_key`) compare the same way
    under both. So a mult lookup goes to the server when a requested name is not printable
    ASCII, finds nothing, or searches a field that is not all printable ASCII; and
    ``get_metadata`` asks the server about a category list its copy does not match in
    full, that holds a name that is not printable ASCII, or that is looked up while a
    displayed table's label or name is not printable ASCII. The function lives in
    :mod:`opus_support` because the import keys its cache of a field's values the same
    way (:ref:`dev_guide_import_steps_do_import_mult`).

.. _dev_guide_webapp_tools_file_utils:

opus_app.apps.tools.file_utils
------------------------------

Lookups against ``obs_files``, the table listing every file of every observation. Every
function here starts from one or more OPUS IDs and returns files that belong to them,
joined to the ``obs_general`` view while the database holds another generation's rows, so
an OPUS ID a generation the database does not serve shares returns only the served
observation's files.
**Nothing here writes to the database, and nothing here touches the filesystem** -- the
size and the checksum are columns the import wrote from a shelf.

:func:`~opus_app.apps.tools.file_utils.get_pds_products`
    An observation's PDS products, nested by OPUS ID, then by version, then by product
    type. ``loc_type`` selects what each entry is: ``'url'`` a public URL, ``'path'`` an
    on-disk path, ``'raw'`` a dictionary carrying both plus the checksum, the size and
    the category. A requested product type may carry ``@<version>``; a bare type matches
    the current version only, matching the download endpoint's behavior. Every requested
    OPUS ID appears in the result, keyed as the caller spelled it, even if it has no
    files. A spelling finds the stored ID it equals under the column's collation
    (:func:`~opus_app.apps.tools.sql_builder.ascii_collation_key`: any case, accents
    folded, trailing spaces ignored), so several spellings of one ID each get its files.
    The files are read newest
    version first, then by the product types' display order, and last by
    ``file_number``, so the files of one product type keep the order the import wrote
    them in.

:func:`~opus_app.apps.tools.file_utils.get_pds_preview_images`
    The preview images at one or more of the four sizes, from the JSON view set the
    import stored in ``obs_preview.preview_images``. A caller that read the JSON with
    a page of results passes it in; otherwise each observation's row is looked up by
    its OPUS ID. Each size contributes a URL,
    alternative text, a byte size and the two dimensions. A missing preview yields the
    "not found" placeholder, or is skipped entirely under ``ignore_missing``.

:func:`~opus_app.apps.tools.file_utils.get_displayed_browse_products`
    The medium and full-size browse products the Details tab shows, paired by their
    common basename. One observation can legitimately have several.

.. _dev_guide_webapp_tools_dictionary:

opus_app.apps.tools.dictionary
------------------------------

The two data-dictionary tables and the tooltip lookup against them.
:class:`~opus_app.apps.tools.dictionary.Contexts` is one namespace of terms and
:class:`~opus_app.apps.tools.dictionary.Definitions` is one term's definition within one
context; :ref:`dev_guide_dictionary` describes where their contents come from.

Both are **unmanaged**, because the import pipeline writes them and the web application
never does. Both came from Django's ``inspectdb``, and their field definitions are
reproduced verbatim: a field changed here would silently stop matching the table.

:func:`~opus_app.apps.tools.dictionary.get_definition` is the lookup, made against a
copy of ``definitions`` each worker process reads whole on first use and keeps, and
compared the way the server's collation compares
(:func:`~opus_support.collation.collation_key`).
:func:`~opus_app.apps.tools.dictionary.get_def_for_tooltip` is the tooltip's use of it: a
missing definition is logged as an error **except** under a ``MULT_`` context, because a
mult value legitimately has none.

They live in ``tools`` rather than in an app of their own because ``paraminfo``, ``ui``
and ``cart`` all use them.

.. _dev_guide_webapp_tools_file_size:

opus_app.apps.tools.file_size
-----------------------------

:func:`~opus_app.apps.tools.file_size.nice_file_size` renders a byte count the way the
cart displays it: powers of 1024, a single-letter suffix, and **the fractional part
truncated rather than rounded**, so 1,048,575 bytes reads as ``1023K`` and not ``1M``.

Its output is part of the public API -- the cart status endpoint reports it -- and it
appears in the golden response fixtures, so every string it produces is fixed rather than
a formatting choice open to revision.

.. _dev_guide_webapp_tools_middleware:

opus_app.apps.tools.opus_middleware
-----------------------------------

:class:`~opus_app.apps.tools.opus_middleware.StripWhitespaceMiddleware` is the one
OPUS-authored entry in ``MIDDLEWARE``, and it is last in the chain. It strips each line's
leading whitespace, collapses trailing whitespace to a newline, and drops blank lines from
any response whose content type is text.

Two things about it are worth knowing: a response beginning with a ``<!--NOSTRIP-->``
marker has the marker removed and is otherwise left alone, and a response carrying **no**
``Content-Type`` header at all -- which a cached 304 does not -- raises
:exc:`KeyError`, which the class documents rather than hides.

API reference
-------------

:doc:`api_opus_app.apps.tools`
