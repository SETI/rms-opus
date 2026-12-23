.. _dev_guide_import_extending:

Extending the Import Pipeline
=============================

Five things get added to the import pipeline often enough to have a recipe: a metadata
column, a bundle, an instrument or a mission, a unit, and a database brand. The web
application's extension points are in :ref:`dev_guide_webapp_extending`, and a
log-analyzer configuration for a different site is in :ref:`dev_guide_log_analyzer`.

**Every one of these ends the same way: run an import and read the error log.** Nothing
else exercises the code that reads a PDS label. :ref:`dev_guide_import_running` says how,
and :ref:`dev_guide_import_fixture` is what covers the pipeline without holdings.

.. _dev_guide_extending_column:

Adding a metadata column
------------------------

1. **Add the column to the table's schema** in
   ``src/opus_import/table_schemas/<table>.json``, at the position it should occupy.
   :ref:`dev_guide_table_schemas` describes every key. At a minimum it needs
   ``field_name``, ``field_type`` and ``data_source``; to be searchable it also needs
   the ``pi_*`` keys, and ``pi_category_name`` is the one whose presence makes it a
   field at all.
2. **Write the field method** on whichever class in the obs hierarchy knows the answer
   -- the table module if every mission computes it the same way, a mission module if a
   mission differs, a bundle module if only one archive does.
   :ref:`dev_guide_import_obs_mro` is what decides which of those actually answers the
   call. The method is named ``field_obs_<table>_<column>``, where ``<table>`` is the
   schema file's name without the ``obs_`` and ``<column>`` is ``field_name``;
   :func:`~opus_import.steps.do_import_obs.field_function_name` is the rule, and a name
   it cannot produce is a method that is never called.
3. **Give it the return type its column implies.** The aliases are in
   :mod:`opus_import.obs.field_types`, and
   ``tests/opus_import/test_obs_field_annotations.py`` is what checks that every
   method's annotation matches its schema column. **That test is the authority on what a
   method has to return**, not any list written down here. Remember that the *form type*
   decides, not the storage type: a flag column returns a
   :class:`~opus_import.obs.field_types.MultField`, not a bool.
4. **Add a definition** if the field is user-visible: ``pi_dict_context`` and
   ``pi_dict_name`` name the data-dictionary term whose text becomes the tooltip, and
   ``definition`` carries the text itself. See :ref:`dev_guide_dictionary`.
5. **Import a bundle and look at the error log.** A column with no ``param_info`` row is
   invisible, which ``--validate`` reports. A value of the wrong type is reported
   as the bundle is imported (:mod:`~opus_import.steps.do_import_obs`), not by
   validation, which reads only what was stored.
6. **Decide the schema version and record the schemas**, as
   :ref:`dev_guide_table_schemas_version` describes: the unit suite fails until the
   changed schema is recorded.

.. code-block:: python

    # In the class that knows the answer -- a table module, a mission module, or a
    # bundle module. The return type is decided by the schema column, and checked by
    # tests/opus_import/test_obs_field_annotations.py.
    def field_obs_instrument_coiss_my_new_column(self) -> StrField:
        return self._some_index_col('MY_NEW_LABEL_KEYWORD')

.. _dev_guide_extending_bundle:

Adding a bundle
---------------

A bundle whose instrument OPUS already imports needs a leaf class and a registry entry
saying which one to use.

1. **Add an entry to** ``BUNDLE_INFO`` **in**
   :mod:`opus_import.config_bundle_info`. :ref:`dev_guide_import_config_bundle_info`
   describes every key. Put it where its regular expression will not be shadowed by
   an earlier, broader one: :func:`~opus_import.steps.do_import_tables.lookup_vol_info`
   takes the **first** match.
2. **Add the leaf class**, in ``src/opus_import/obs/obs_volume_<name>.py`` for a PDS3
   volume set or ``obs_bundle_<name>.py`` for a PDS4 bundle set, deriving from its
   mission's class -- or from an assembly class if the mission has none, as
   :class:`~opus_import.obs.obs_volume_ebrocc_xxxx.ObsVolumeEBROCCxxxx` does. Read
   :ref:`dev_guide_import_obs_mro` first.
3. **Override only what differs.** Everything the mission and the table modules already
   answer correctly should be left alone. :ref:`dev_guide_import_obs_classes` is a
   catalog of what each existing leaf found it had to override, which is the quickest
   guide to what a new one is likely to need.
4. **Run the import.**

.. code-block:: python

    """The obs class for MYVOL_xxxx.

    One sentence saying what instrument and what mission this volume set holds.
    """

    from __future__ import annotations

    from opus_import.obs.field_types import FloatField, MultFieldRet, StrField
    from opus_import.obs.obs_volume_mymission_common import ObsVolumeMyMissionCommon


    class ObsVolumeMYVOLxxxx(ObsVolumeMyMissionCommon):
        """The observations of MYVOL_xxxx.

        Its ``field_obs_*`` methods each fill the schema column their name ends in.
        """

        # --- The contract ObsBase declares --------------------------------------
        # Every method but a field_obs_* one carries a docstring; see
        # dev_guide_conventions for the one standing exemption.
        @property
        def instrument_id(self) -> str | None:
            """The OPUS instrument id.

            Returns:
                ``'MYINST'`` always; this volume set holds one instrument.
            """
            return 'MYINST'

        @property
        def inst_host_id(self) -> str:
            """The OPUS instrument host id.

            Returns:
                ``'MY'`` always.
            """
            return 'MY'

        @property
        def mission_id(self) -> str:
            """The OPUS mission id, which selects the obs_mission_* table.

            Returns:
                ``'MY'`` always.
            """
            return 'MY'

        @property
        def primary_filespec(self) -> str | None:
            """The path, relative to the holdings root, of this observation's file.

            Returns:
                The path, or None for an index row naming no data file.
            """
            # This must be computable from the PRIMARY index alone, never from a
            # supplemental one: it is what finds the matching supplemental row, and
            # it is what the OPUS ID is derived from.
            return self._index_col('FILE_SPECIFICATION_NAME')

        # --- What ObsGeneral requires -------------------------------------------
        def field_obs_general_planet_id(self) -> MultFieldRet: ...

        def field_obs_general_quantity(self) -> MultFieldRet: ...

        def field_obs_general_observation_type(self) -> MultFieldRet: ...

        # --- Then one method per column of every other table this bundle fills
        #     that the mission and table modules do not already answer correctly.
        def field_obs_wavelength_wavelength1(self) -> FloatField: ...

        def field_obs_pds_product_id(self) -> StrField: ...

The skeleton is a **starting point, not a specification**. What a class actually has to
supply is decided by the schemas of the tables its bundles fill, and
``tests/opus_import/test_obs_field_annotations.py`` is what says whether the set is
complete and what each method must return.

.. _dev_guide_extending_instrument:

Adding an instrument or a mission
---------------------------------

This is the bundle recipe plus the configuration data that says the instrument exists.

1. **Edit** :mod:`opus_import.config_data`. Add the mission to
   ``MISSION_ID_TO_MISSION_NAME`` and ``MISSION_ID_TO_MISSION_TABLE_SFX``, its
   spacecraft to ``INST_HOST_ID_TO_MISSION_ID`` and ``INST_HOST_ID_TO_INST_HOST_NAME``,
   and the instrument to ``INSTRUMENT_ID_TO_MISSION_ID`` and
   ``INSTRUMENT_ID_TO_INSTRUMENT_NAME``. If the new tables are of a kind
   ``TABLES_TO_POPULATE`` does not already cover, add them there too -- but an ordinary
   new mission or instrument needs no change to that list, because its mission,
   instrument and surface-geometry entries carry placeholders that are substituted per
   bundle. ``obs_general.json`` lists the values of ``mission_id``, ``inst_host_id`` and
   ``instrument_id`` in their ``mult_options``, so add an entry there for each value
   added, with an id the list does not use and an integer pin
   (:ref:`dev_guide_table_schemas`); a value missing from the list is an import error.
2. **Add the table schemas** the new mission and instrument tables need -- one JSON file
   per table, named after the table. A table with no schema file is silently skipped, so
   a missing file looks like a table nobody fills rather than an error.
3. **Usually nothing to do in** :mod:`opus_import.steps.do_table_names` **or**
   :mod:`opus_import.steps.do_partables`. Both generate their rows by looping the maps
   you edited in step 1, so adding one by hand would give the table a **second** row and
   a second display position. A row has to be written in
   :func:`~opus_import.steps.do_table_names.build_table_names_rows` only for a table of a
   *new kind* -- neither a mission nor an instrument table, as ``obs_wavelength`` is --
   because those are written out individually. A table of a new kind with no row has no
   "Constraints" section and its fields are invisible.
4. **Add any target names the instrument uses.** A ``TARGET_NAME`` that
   ``TARGET_NAME_INFO`` does not describe is an error per observation. Add the target
   there, or -- if it is a spelling of a body OPUS already knows -- add the fold to
   ``TARGET_NAME_MAPPING``. Adding a new *target class* means adding it to the ``enum``
   field and the ``mult_options`` of ``obs_general.json`` as well, or the import rejects
   the value it stores.
5. **Add any label parsing** the instrument needs to :mod:`opus_import.instruments` --
   and remember that only ``PDSTABLE_REPLACEMENTS`` is consulted; an entry added to
   ``PDSTABLE_PREPROCESS`` has to be switched on as well as written.
6. **Add the mission class**, naming its file the way the existing mission modules are
   named -- read those off ``src/opus_import/obs/`` rather than from here, because they
   do not all follow one spelling and not every entry in the mission map has a module at
   all. Add its ``_pds3``/``_pds4`` halves if the mission has both, then the leaf classes
   for its bundles as above.
7. **Regenerate the Django models**: ``scripts/models/create_opus_models.sh`` rewrites
   ``src/opus_app/apps/search/models.py`` from a populated database. New tables do not
   exist to the web application until it has been run. See
   :ref:`dev_guide_webapp_search`.

.. _dev_guide_extending_target:

Adding a surface geometry target
--------------------------------

Add the target to ``TARGET_NAME_INFO`` if it is not already there: a name missing from
it never reaches the surface geometry code.

.. _dev_guide_extending_unit:

Adding a unit
-------------

Units live in :mod:`opus_support.units`, in ``UNIT_FORMAT_DB``: a unit id maps to its
units, each unit's conversion factor to the id's default unit, and the functions that
parse and format a value in it.

1. **Add the unit** to the unit id's ``conversions``, in the order it should be offered
   to the user. **Order does not decide the default**: each unit id carries an explicit
   ``'default'`` key naming the unit its values are stored in, and
   :func:`opus_support.units.get_default_unit` returns that. The two agree for every
   unit id, which is exactly why inserting a unit at the front will not change the
   default and will not look like it failed.
2. **Add tests.** :mod:`opus_support` carries a standing demand for 100% coverage, and a
   unit needs its parse and its format tested in both directions, including the values
   it rejects.
3. **Reference it from a schema** by putting the unit id after the ``:`` in a column's
   ``pi_form_type``. :mod:`opus_import.steps.do_param_info` validates that the id
   exists, so a typo fails the import rather than reaching a user.

A field's available units are what the :ref:`API guide's field table <availablefields>`
lists, and that table is generated from the schemas, so a new unit appears there as soon
as a column names it. The web application reads the same functions -- see
:ref:`dev_guide_webapp_search` for where units are parsed out of a query string.

.. _dev_guide_extending_brand:

Adding a database brand
-----------------------

The pipeline's database layer is written against an abstraction that MySQL and
PostgreSQL each implement (:ref:`dev_guide_import_db_mysql`,
:ref:`dev_guide_import_db_postgresql`); another brand implements it the same way.

1. **Implement every abstract member** of
   :class:`~opus_import.importdb.super.ImportDBSuper`, listed in
   :ref:`dev_guide_import_db_importdb`; a class that lacks one cannot be instantiated. Its
   constructor takes a :class:`~opus_import.importdb.settings.ConnectionSettings`. The
   layers own every flow brands share -- the catalog's caches and the walk from a table
   schema to a neutral definition, packets of rows, the bulk load's chunks, guard and
   fall back, the index build, and what a read-only run answers -- so most abstract
   members are hooks that render one statement or send one unit: a brand never walks a
   schema, splits rows or keeps a cache itself. One contract is not optional: every
   identifier must be validated before it is quoted, because quoting alone does not
   escape the quote character. Two of the abstract members are how the brand's driver
   sends a statement, ``_run_statement``, and which of its errors are the database's,
   ``_translate_error``; every statement goes through the base class's ``_run`` or
   ``_statements``, which commit, translate and log the same way for every brand
   (:ref:`dev_guide_import_db_statements`).
2. **Add the branch** to :func:`opus_import.importdb.get_db`.
3. **Check the web application's side.** :mod:`opus_app.settings` maps both
   brands :data:`~opus_config.config.DATABASE_BRANDS` accepts to an engine and a
   connection, and the application's SQL is rendered for each through
   :mod:`opus_app.apps.tools.sql_dialect`, against the tables that brand's import
   writes (:ref:`the MySQL brand's types <dev_guide_import_db_type_mapping>`,
   :ref:`the PostgreSQL layout <dev_guide_import_db_pg_layout>`). A brand's import
   has to write the layout the application's dialect for that brand reads.
4. **Check the schema translation.** The brand's ``_create_table_statement`` and
   ``_read_columns``, behind
   :meth:`~opus_import.importdb.catalog.ImportDBCatalog.create_table` and
   :meth:`~opus_import.importdb.catalog.ImportDBCatalog.table_info`, are a matched pair:
   the first turns a definition's ``field_type`` into the brand's SQL type
   (:ref:`dev_guide_import_db_definition`) and the second reads a column's SQL type back
   as a ``field_type``. Where the brand gives each ``field_type`` a type of its own, as
   MySQL's does, that is the schema's ``field_type``; where it gives several one type,
   as PostgreSQL's layout does, it is the ``field_type`` the brand maps that type back
   to, which need not be the column's own (:ref:`dev_guide_import_db_type_mapping`).
   :ref:`dev_guide_table_schemas` lists the types a schema may name, and an unrecognized
   one must raise rather than be guessed at, in either direction.

Nothing else in the pipeline names a brand, so there is no third place to change.

Where to go next
----------------

:ref:`dev_guide_table_schemas`
    Every key a schema column may carry.

:ref:`dev_guide_import_obs`
    The contracts a new obs class has to meet.

:ref:`dev_guide_import_fixture`
    How to cover a new bundle type without holdings -- and why a newly registered type
    fails the suite until you do.

API reference
-------------

:doc:`api_opus_import`, :doc:`api_opus_support`
