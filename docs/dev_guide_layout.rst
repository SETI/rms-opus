.. _dev_guide_layout:

Repository Layout
=================

The importable distribution is everything under ``src/``. Everything else --
``tests/``, ``import_tests/``, ``integration_tests/``, ``benchmarks/``, ``scripts/``,
``docs/``, ``perf_test/`` and the root files -- is supporting code that is not installed, with two
deliberate exceptions: ``manage.py`` at the root is a development convenience, and the
package data inside ``src/`` (table schemas, dictionary sources, templates, static
assets) ships in the wheel because the code reads it at run time. How it is found
differs by package: :mod:`opus_import` uses :mod:`importlib.resources`, the log analyzer
loads its Jinja templates by package name, and the Django app's templates and static
files are found by Django's own loaders.

The tree below annotates the directories and files a developer works in. Where a
directory has a chapter of its own, it is named beside it.

::

    rms-opus/
    ├── pyproject.toml            # project metadata, every dependency, the console
    │                             #   scripts the distribution declares, and the
    │                             #   configuration of every tool: ruff, mypy, pytest,
    │                             #   coverage, bandit, vulture, codespell,
    │                             #   pymarkdown, setuptools-scm
    ├── manage.py                 # Django's management command for this checkout; it
    │                             #   calls the same code the installed opus_manage runs
    ├── vulture_whitelist.py      # names vulture cannot see are used, so it stops
    │                             #   reporting them
    ├── .codespell-dictionary.txt # British inflections codespell's own list lacks
    ├── codecov.yml, .readthedocs.yaml
    ├── README.md, CONTRIBUTING.md, CODE_OF_CONDUCT.md, LICENSE
    ├── CLAUDE.md                 # orientation for an AI coding assistant working here
    ├── plans/archive/            # the design documents and the reviews of them behind
    ├── critiques/archive/        #   the current tree; history, not a specification
    ├── archive/                  # code kept as a record, with its tests and guide text;
    │                             #   nothing runs, checks or ships it
    ├── .gitattributes            # marks the vendored asset trees linguist-vendored
    ├── .gitmodules, .vscode/     # submodule pins and editor settings
    ├── .cursor/settings.json     # the same editor settings, for Cursor
    ├── browserstack-logo-600x315.png   # used by the README's acknowledgment
    ├── .claude/
    │   ├── rules/                # the coding and documentation standards every
    │   │                         #   Claude Code session follows
    │   └── skills/               # the task-specific standards: guides, pull requests,
    │                             #   commits, critiques, running the checks
    ├── .github/
    │   ├── workflows/
    │   │   ├── run-tests.yml       # GitHub-hosted: lint, type check, spelling, unit
    │   │   │                       #   tests, import suite on MySQL and on
    │   │   │                       #   PostgreSQL, docs build, package
    │   │   ├── run-integration.yml # self-hosted: full import + golden-response API suite
    │   │   └── publish_to_pypi.yml, publish_to_test_pypi.yml
    │   ├── dependabot.yml        # weekly updates to the actions the workflows use
    │   └── ISSUE_TEMPLATE/, pull_request_template.md
    ├── src/
    │   ├── opus_config/          # the TOML configuration loader, and the
    │   │                         #   opus.toml.template it writes out as
    │   │                         #   the opus_config_template command
    │   ├── opus_support/         # unit, time, clock, angle and orbit conversions,
    │   │                         #   the server's string collation, and what
    │   │                         #   both PostgreSQL clients share
    │   ├── opus_import/          # the import pipeline
    │   │   ├── cli.py, __main__.py       # the command-line surface
    │   │   ├── context.py                # the per-run context every step is handed
    │   │   ├── deferred.py               # what a pool worker records in place of
    │   │   │                             #   database calls and log writes
    │   │   ├── config_data.py            # which missions, instruments and bundles exist
    │   │   ├── config_bundle_info.py     # which obs class and index files a bundle uses
    │   │   ├── config_targets/           # target names, classes and aliases
    │   │   ├── instruments.py            # per-instrument label parsing helpers
    │   │   ├── bundle_descriptors.py     # the command line's bundle descriptors,
    │   │   │                             #   resolved into bundle ids
    │   │   ├── import_util.py            # helpers shared by the steps and the obs classes
    │   │   ├── mult_fields.py            # which columns hold mult ids, and field ids
    │   │   ├── mult_rank.py              # the order a mult field's values are listed in
    │   │   ├── list_junctions.py         # the junction tables of the mult_list columns
    │   │   ├── import_all.py             # opus_import_all, the full-holdings sequence
    │   │   ├── coordinator.py            # starts, tracks and recovers the importers
    │   │   ├── bundle_registry.py        # the bundle registry: id ranges and states
    │   │   ├── import_processes.py       # the importers' table, locks and status
    │   │   ├── primary_index.py          # a bundle's primary index files and sizes
    │   │   ├── schema_version.py         # the schema version this release serves
    │   │   ├── generations.py            # import generations: rows served and hidden
    │   │   ├── table_keys.py             # the keys a table schema declares
    │   │   ├── table_swap.py             # rebuilding tables beside the live ones
    │   │   ├── surface_geometry.py       # obs_surface_geometry_target's categories
    │   │   ├── validation_queries.py     # the rows validation reads, and how
    │   │   ├── import_fault.py           # named failure points for the recovery tests
    │   │   ├── importdb/                 # the SQL backend: super.py (the interface a
    │   │   │                             #   brand inherits), built on the layers
    │   │   │                             #   statements.py, connection.py, catalog.py,
    │   │   │                             #   rows.py, bulk_load.py and index_build.py;
    │   │   │                             #   definition.py (a table schema read as a
    │   │   │                             #   neutral definition), errors.py,
    │   │   │                             #   settings.py (the connection settings
    │   │   │                             #   every brand takes); the MySQL brand,
    │   │   │                             #   mysql.py and mysql_queries.py; and the
    │   │   │                             #   PostgreSQL brand, postgresql/ (a layer
    │   │   │                             #   a module) and pg_layout/ (its table
    │   │   │                             #   layout: types, indexes and names)
    │   │   ├── obs/                      # the obs_* class hierarchy, one row per observation
    │   │   ├── steps/                    # the do_* steps; the do_import_* modules are
    │   │   │                             #   internals of do_import, not steps
    │   │   ├── table_schemas/            # package data: the JSON that defines every OPUS table
    │   │   ├── dictionary_data/          # package data: contexts.csv, the dictionary's
    │   │   │                             #   context tree
    │   │   └── util/                     # hand-run authoring tools, not part of a run
    │   ├── opus_app/             # the Django project
    │   │   ├── settings.py, urls.py, wsgi.py
    │   │   ├── manage.py                 # Django's management command line, installed
    │   │   │                             #   as opus_manage; the checkout's manage.py
    │   │   │                             #   calls it
    │   │   ├── clear_django_cache.py     # a deployment helper, run as a module
    │   │   ├── apps/{search,results,metadata,ui,cart,help,paraminfo,tools}/
    │   │   │                             # the Django apps; search/management/commands/
    │   │   │                             #   holds the opus_manage commands OPUS adds,
    │   │   │                             #   and tools/management/commands/ its runserver
    │   │   ├── templates/                # package data: the project-level templates
    │   │   └── static/                   # package data: the JavaScript, CSS and images
    │   ├── opus_deploy/          # the server deploy chain, shipped so that a server
    │   │                         #   needs no checkout; opus_deploy_scripts writes it
    │   │                         #   out, and running it from inside an installation a
    │   │                         #   deploy replaces is what that avoids
    │   │   └── server/                   # package data: the deploy and database
    │   │                                 #   scripts (dump_db.sh and load_db.sh copy
    │   │                                 #   a database to another server, through
    │   │                                 #   mysqldump on MySQL and through
    │   │                                 #   database/_postgresql.sh's pg_dump on
    │   │                                 #   PostgreSQL), the log-analyzer cron
    │   │                                 #   templates, and deploy.env.template, the
    │   │                                 #   contract for the secrets/deploy.env
    │   │                                 #   beside a copy
    │   └── opus_log_analyzer/    # the log analyzer
    │       ├── log_analyzer.py, error_analyzer.py   # its two programs
    │       ├── opus/                     # what only OPUS logs need
    │       └── templates/                # package data: the Jinja report templates
    ├── tests/                    # the holdings-free suite; `pytest` alone runs this and
    │                             #   nothing else, because testpaths names it
    │   ├── fixtures/opus_ci.toml # the dummy configuration the GitHub-hosted jobs use
    │   │                         #   (the self-hosted one writes a real opus.toml)
    │   └── opus_packaging/       # what the distribution promises rather than what the
    │                             #   code computes: the console-script entry points, and
    │                             #   the deploy chain's two shell scripts, run as shell
    ├── import_tests/             # the import pipeline end to end against the checked-in
    │   │                         #   mini-holdings fixture; needs MySQL or
    │   │                         #   PostgreSQL, no holdings
    │   ├── tools/                # the recorder, the builder and the golden generator
    │   ├── goldens/              # the expected contents of every table the import writes
    │   └── fixtures/             # the negative cases and the unexecuted-method whitelist
    ├── integration_tests/        # the suites that need an imported database and the
    │   │                         #   holdings behind it; run them by naming this directory
    │   ├── .coveragerc           # the 100% gate's coverage configuration
    │   ├── brand.py              # what the suites do differently on MySQL and PostgreSQL
    │   ├── test_api/             # the golden-response API suite
    │   ├── apps_db_tests/        # the per-app database tests
    │   └── test_db_data/, test_perf/
    ├── benchmarks/               # the benchmark harness: import, database and web
    │   │                         #   measurements on servers it starts itself
    │   ├── brand_copy/           # copies a MySQL import into PostgreSQL, value for value
    │   ├── pg_compare/           # compares two schemas of the PostgreSQL server
    │   ├── scenarios/            # what is measured, and the owned servers' settings
    │   └── scratch/              # each session's raw logs and captures; not committed
    ├── scripts/
    │   ├── run-all-checks.sh     # every check this repository gates on, in one command
    │   ├── read-docs.sh          # builds the docs with -W -n and opens the HTML index;
    │   │                         #   a developer convenience, not a gate
    │   ├── automated_tests/      # what the self-hosted integration workflow runs
    │   ├── import/               # wrappers around the import pipeline
    │   ├── models/               # regenerates apps/search/models.py from the database
    │   └── releases/             # the version-tag flow
    ├── docs/                     # this documentation
    │   └── _ext/                 # the two build-time generators, described below
    └── perf_test/                # a standalone performance experiment, outside every gate

Part of ``docs/`` is generated rather than written:

* ``docs/_build/`` holds the rendered documentation and is never committed.
* Several pages under ``docs/`` are written by the extensions in ``docs/_ext/``
  before each build and are git-ignored: the API reference's ``automodule`` pages
  (``api_reference.rst`` and ``api_opus_*.rst``) and the API guide's metadata-field
  table (``api_guide_fields_table.rst``). Changing what they contain means changing
  the generator, not the file. See :ref:`dev_guide_testing` for how to run them.

``src/opus_app/apps/search/models.py`` is also generated -- by
``scripts/models/create_opus_models.sh``, from a populated database -- but it *is*
committed, because rebuilding it needs a database. It is excluded from ruff for the
same reason, and a hand edit to it does not survive the next regeneration.
:ref:`dev_guide_webapp_search_models` describes what it holds and how to regenerate it.

Which chapter covers what
-------------------------

.. list-table::
   :header-rows: 1
   :widths: 44 56

   * - Directory
     - Chapter
   * - ``src/opus_import/`` -- the pipeline as a whole
     - :ref:`dev_guide_import`, :ref:`dev_guide_import_running`
   * - ``src/opus_import/config_*``, ``instruments.py``
     - :ref:`dev_guide_import_config`
   * - ``src/opus_import/steps/``
     - :ref:`dev_guide_import_steps`
   * - ``src/opus_import/obs/``
     - :ref:`dev_guide_import_obs`, :ref:`dev_guide_import_obs_classes`
   * - ``src/opus_import/importdb/``, ``import_util.py``, ``bundle_descriptors.py``
     - :ref:`dev_guide_import_db`
   * - ``src/opus_import/context.py``, ``cli.py``, ``util/``
     - :ref:`dev_guide_import`, :ref:`dev_guide_import_running`
   * - ``src/opus_import/import_all.py``, ``coordinator.py``, ``import_processes.py``
     - :ref:`dev_guide_import_running`
   * - ``src/opus_import/table_schemas/``
     - :ref:`dev_guide_table_schemas`
   * - ``src/opus_import/dictionary_data/``
     - :ref:`dev_guide_dictionary`
   * - ``src/opus_app/`` -- the project as a whole
     - :ref:`dev_guide_webapp`, :ref:`dev_guide_webapp_running`
   * - ``src/opus_app/apps/tools/``
     - :ref:`dev_guide_webapp_tools`
   * - ``src/opus_app/apps/search/``
     - :ref:`dev_guide_webapp_search`
   * - ``src/opus_app/apps/{results,metadata,cart}/``
     - :ref:`dev_guide_webapp_results`
   * - ``src/opus_app/apps/{ui,help,paraminfo}/``, ``templates/``, ``static/``
     - :ref:`dev_guide_webapp_ui`
   * - ``src/opus_config/``
     - :ref:`dev_guide_config`
   * - ``src/opus_support/``
     - :ref:`dev_guide_opus_support`
   * - ``src/opus_log_analyzer/``
     - :ref:`dev_guide_log_analyzer`
   * - ``tests/``, ``import_tests/``, ``integration_tests/``
     - :ref:`dev_guide_testing`, :ref:`dev_guide_import_fixture`
   * - ``benchmarks/``
     - :ref:`dev_guide_benchmarks`
   * - ``src/opus_deploy/``
     - :ref:`user_guide_deployment`
   * - ``.github/workflows/``
     - :ref:`dev_guide_environment`
