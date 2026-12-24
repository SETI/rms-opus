.. _user_guide_installation:

Installing OPUS on a Server
===========================

This chapter describes bringing a complete OPUS server up from nothing.

**Almost none of it is done by hand.** The distribution ships the scripts that install
OPUS, import the holdings and deploy the result, and ``opus_deploy_scripts`` writes them
onto the server. What you do by hand is create one virtual environment, write them out,
and fill in one file of settings; the scripts do the rest, and they are the same scripts
that upgrade the server afterwards.

There is nothing to clone and nothing to build. Every installation the scripts create is
a virtual environment with the released ``rms-opus`` distribution in it, from PyPI, with
the extra of its database brand, which brings that brand's driver.

For a **development checkout** rather than a server, read :ref:`dev_guide_environment`
instead; it is shorter, and it installs from source.

.. _user_guide_installation_shape:

How a server is put together
----------------------------

``/opt/opus`` throughout this guide is **the location it recommends, not one OPUS
requires**: nothing in OPUS or in the scripts has a built-in path. The installation root
is whatever ``OPUS_DIR`` in ``deploy.env`` says, the deploy directory is wherever you
write the scripts out, and either can be anywhere the OPUS account can read and write --
``/srv/opus``, ``/var/lib/opus``, a mounted volume. Substitute your own throughout, or
keep these if you have no reason to prefer another.

Two directories, and neither is inside the other's business.

**The deploy directory** holds the scripts and the settings they read. It is written by
``opus_deploy_scripts``, it is not an OPUS installation, and nothing a deploy does
replaces it::

    /opt/opus/deploy/
        README.txt                     the short version of this chapter
        CHAIN_VERSION                  the release these scripts came from
        deploy.env.template            the settings file to copy
        secrets/deploy.env             ... and your filled-in copy, mode 0600
        import_and_deploy/*.sh         the import and the two deploys
        database/*.sh                  copying a database to a second server
        log_analyzer/*_template        cron templates for the log reports

**The installation root** holds what the scripts build. Every deploy creates a complete
new installation and switches to it; nothing is ever upgraded in place::

    /opt/opus/staged/<database>_<timestamp>/
        opus_venv/                 a virtualenv with the released rms-opus in it
        opus.toml                  this installation's configuration, mode 0600
        wsgi.py                    symlink to the wsgi module inside opus_venv
    /opt/opus/deployed  -> staged/<database>_<timestamp>    what the web server serves
    /opt/opus/import    -> staged/<database>_<timestamp>    what an import is using
    /opt/opus/opus_logs/       the web application's log
    /opt/opus/import_logs/     one directory per import run
    /opt/opus/downloads/       zipped cart files, and
    /opt/opus/manifests/       their manifests
    /opt/opus/static_media/    where collectstatic gathers the static files

That shape follows from one fact about OPUS: **a release that changes the table schemas
cannot read a database an earlier release imported.** Every OPUS table is created by the
import pipeline from the JSON schemas that ship with a release, so the code and the
database it built have to move together. A deploy that upgraded the running installation
would serve one release's code against another release's database for as long as it took
to finish; instead, the new installation is built beside the running one, and the switch
is a single rename of the ``deployed`` symlink.

It also means the previous installation is still on disk after a deploy, so going back is
another switch rather than a rebuild. :ref:`user_guide_deployment` is the full account.

.. _user_guide_installation_prereqs:

Prerequisites
-------------

All of these are the machine's, installed before OPUS is. The only Python packages you
install by hand are in :ref:`the next section <user_guide_installation_bootstrap>`, into a
virtual environment created there; every other Python package a server needs is installed
by the scripts, into the installations they build.

**Python 3.12 or later.** Each installation's virtual environment is built with
``python3.12`` unless ``deploy.env`` names another one in ``OPUS_PYTHON``.

**A database server: MySQL 8.0.19 or later, or PostgreSQL 16 or later.** OPUS imports
into either and serves from either, with the same scripts; ``OPUS_DB_BRAND`` in
``deploy.env`` says which (:ref:`user_guide_installation_deploy_env`).
:ref:`user_guide_installation_database` gives what each brand's server needs: the
release, the client programs, and the account and the database OPUS connects to.

The server an import writes to does its work faster with a few settings, none of which
the import needs in order to run, and the server that answers searches needs its memory
sized from the imported database. :ref:`user_guide_database_server` gives both, for each
brand, with what each setting does for OPUS.

**What the brand's driver needs.** Each installation takes the extra of the brand
``OPUS_DB_BRAND`` names, which brings that brand's Python driver. On MySQL it is
``mysqlclient``, from the ``mysql`` extra, which ships no Linux wheel and is compiled as
each installation is built, so it needs the MySQL client development headers. On Debian
or Ubuntu::

    sudo apt-get install pkg-config default-libmysqlclient-dev build-essential

On PostgreSQL it is ``psycopg``, from the ``postgresql`` extra, whose binary build carries
its own client library, so it needs no package.

**A Unix account for OPUS**, which the web server's workers run as and which every deploy
script has to be run as. Everything a deploy creates belongs to whoever ran it, including
an ``opus.toml`` at mode 0600, so a deploy run as anyone else -- root, most easily --
builds an installation the web server cannot read. The scripts refuse rather than letting
that reach the switch. That account also needs ``sudo`` for three ``systemctl`` commands:
the switch stops the web server, restarts the cache, and starts the web server again.

This is an example of making one, on a system with ``useradd``, and of checking the
result -- ``useradd`` says nothing at all when it succeeds::

    sudo useradd --system --create-home --shell /bin/bash opus
    id opus

``opus`` is the name this guide uses, and ``OPUS_USER`` in ``deploy.env`` is what says
which account you actually chose. It needs a **shell**, because the deploys are run as
it, and a **home directory**, because ``pip`` writes a cache into one. An account that
already exists is fine: ``useradd`` will say so and change nothing.

**A web server.** :ref:`user_guide_web_server` has worked configurations for Apache with
``mod_wsgi`` and for nginx in front of gunicorn or uWSGI. Under Apache, the deploy runs
``pip install mod-wsgi`` inside each installation it builds, which compiles against
Apache's own headers::

    sudo apt-get install apache2 apache2-dev

**memcached**, strongly recommended. It is the cache several worker processes answer
from, and emptying it is how a deploy stops the new database being described by results
computed against the old one. Install the **daemon** here; the scripts install its
``pymemcache`` client into every installation they build::

    sudo apt-get install memcached libmemcached-tools

Without memcached running, OPUS falls back to Django's per-process local-memory cache: it
works, more slowly, and the cache-emptying step of a deploy has nothing shared to empty.
:ref:`dev_guide_webapp_running` describes the fallback.

OPUS reaches memcached at ``127.0.0.1:11211``, the port the distribution's package
listens on, unless ``OPUS_CACHE_LOCATION`` in ``deploy.env`` names another. **A memcached
started with** ``-s`` **listens on that Unix socket alone**, with no TCP port at all, so a
server set up that way names the socket there, as ``unix:`` and its path. ``systemctl
status memcached`` shows the command line memcached was started with.

Nothing else is needed to install it. **Later**, once the site is serving, this is how to
watch the cache being used -- the counters once a second, with what changed highlighted,
which is how you see requests being answered from it and a deploy emptying it::

    watch -n1 -d 'memcstat --servers 127.0.0.1'

For a memcached on a socket, ``--servers`` takes the socket's path instead.
``memcstat`` comes from ``libmemcached-tools`` rather than from ``memcached``, which is
why the install line above takes both packages.

**wkhtmltopdf**, only for the help pages' PDF downloads. Every other page works without
it, and nothing else in OPUS uses it. It has to be a build **with patched Qt**: the pages
are rendered with a page-number footer, which is one of the features a build against the
system Qt does not have, so a distribution package fails on the request rather than
producing a plainer PDF. That is what a machine has to say for itself::

    $ wkhtmltopdf --version
    wkhtmltopdf 0.12.4 (with patched qt)

**Install it from the project's own release rather than from the distribution**, whose
package is the unpatched build. These are the binaries the Ring-Moon Systems Node runs,
for Linux on
x86-64::

    cd /tmp
    wget https://github.com/wkhtmltopdf/wkhtmltopdf/releases/download/0.12.4/wkhtmltox-0.12.4_linux-generic-amd64.tar.xz
    tar xvf wkhtmltox-0.12.4_linux-generic-amd64.tar.xz
    sudo mv wkhtmltox/bin/wkhtmlto* /usr/bin/

The download and the unpacked ``wkhtmltox/`` are left behind in ``/tmp``, which is where
they can be deleted or ignored; only what was moved to ``/usr/bin`` is installed. The
glob takes ``wkhtmltoimage`` along with ``wkhtmltopdf``; they ship together, and the one
the help pages call ends up on the path either way. 0.12.4 is the release the Ring-Moon
Systems Node runs; the project is archived, so that releases page is a fixed list
rather than a moving one, and a later release from it does as well, as long as
``--version`` says patched.

**The PDS holdings**, mounted read-only. The import needs them to run at all; the web
application needs them to serve product files. Both a PDS3 and a PDS4 root are
configured, and the scripts check that ``volumes/`` exists under the first and
``bundles/`` under the second before doing anything.

**Each root has to be a directory of a particular name**: ``holdings`` for PDS3 and
``pds4-holdings`` for PDS4. ``pdsfile``, which reads the holdings for the import, finds a
file's place in them by that name, and the scripts refuse a root named otherwise. It does
not resolve symbolic links, so a root mounted under another name is given a link of the
right name::

    sudo ln -s /volumes/pdsdata-production/pds3-holdings /opt/opus/holdings

**A mail transport**, only if you want the import to mail its log when it finishes. An
import runs detached, so that mail is how anyone finds out it ended.
Without one, leave ``OPUS_IMPORT_MAIL_TO`` empty and read the log where it was written.

.. _user_guide_installation_database:

The database server
-------------------

Every import builds an OPUS database of its own, named for the moment it started, and a
deploy switches the site to it by that name. On MySQL each OPUS database is a MySQL
database on the server. On PostgreSQL each is a **schema** of one PostgreSQL database,
the one ``OPUS_DB_DATABASE`` in ``deploy.env`` names: an import creates its schema there,
a deploy switches to it, and the sessions and carts are carried over from the schema
being served to it, all within that one database. So wherever this guide and
:ref:`user_guide_deployment` speak of an OPUS database -- the database an import builds,
the one a deploy names, the one being served -- on PostgreSQL it is that schema.

.. _user_guide_installation_mysql:

A MySQL server
~~~~~~~~~~~~~~

**The version.** MySQL 8.0.19 or later: the import pipeline writes its multi-row upserts
with the ``AS new`` row alias that 8.0.19 added. See :ref:`dev_guide_import_db_importdb`
for why that is the floor. OPUS compares most text without regard to case or accents.
On MySQL every text column but the ASCII ones has the collation ``utf8mb4_0900_ai_ci``,
which does that, and the ASCII ones ``ascii_general_ci``, which ignores case. The import
creates each database without naming a character set, so the database takes the
server's own, which are ``utf8mb4`` and ``utf8mb4_0900_ai_ci`` by default: leave
``character_set_server`` and ``collation_server`` at those values.

**The client programs** ``mysqldump`` and ``mysql``, for the machine that runs the deploy
scripts: the scripts in ``database/`` copy a database to a second server with them
(:ref:`copying a database <user_guide_deployment_mysql_copy>`). The Python driver
needs the MySQL client development headers: a deploy with the MySQL brand installs
``rms-opus[mysql]``, the distribution with its extra that brings ``mysqlclient``, which
is compiled as it is installed (:ref:`user_guide_installation_prereqs`).

**The account.** The import creates each OPUS database itself, and every table in it, so
the account OPUS connects as needs to create and drop databases, tables and views
(``CREATE VIEW``, since ``obs_general`` is a view), and ``SHOW VIEW``, without which
``dump_db.sh`` cannot dump that view for a second server. ``OPUS_DB_USER`` and
``OPUS_DB_PASSWORD`` in ``deploy.env`` say which account that is. An account that may
change the server's global settings lets the import turn on ``local_infile`` for its
bulk load (:ref:`user_guide_database_server_settings_mysql`). A second server
(``OPUS_PEER_DB_HOST``) has the same account, with the same password.

**A statement's time.** OPUS limits the autocomplete's statements itself, and MySQL
stops a regular expression's match at ``regexp_time_limit`` and fails the search, so
the account needs no limit of its own (:ref:`user_guide_database_server_time_limit`).

.. _user_guide_installation_postgresql:

A PostgreSQL server
~~~~~~~~~~~~~~~~~~~

**The version.** PostgreSQL 16 or later, built with ICU: OPUS gives most text columns an
ICU collation that compares text without regard to case or accents, and creates it in
each schema. 16 is the release Ubuntu 24.04 packages, and 16 and 19 are the releases
OPUS is tested on. The import refuses a server older than 16. A build has ICU when this
query, run on it, counts more than none::

    SELECT count(*) FROM pg_collation WHERE collprovider = 'i';

**The packages**, on Ubuntu 24.04::

    sudo apt-get install postgresql-16 postgresql-client-16

The first is the server, for the machine that runs it. The second is the client programs
``pg_dump``, ``pg_restore`` and ``psql``, for the machine that runs the deploy scripts:
the scripts in ``database/`` copy a schema to a second server with them
(:ref:`copying a schema <user_guide_deployment_postgresql_copy>`). They have to be of the server's major release or a later
one, because ``pg_dump`` refuses to dump a server newer than itself; with a second
server, of the second's release or an earlier one, as that copy says. The Python driver
needs no package: a deploy with the PostgreSQL brand installs ``rms-opus[postgresql]``,
the distribution with its extra that brings ``psycopg``, whose binary build carries its
own client library.

**The account and the database.** As the server's superuser, create the account OPUS
connects as and the database its schemas go in, owned by that account::

    sudo -u postgres createuser --pwprompt opus
    sudo -u postgres createdb --owner=opus --encoding=UTF8 --template=template0 opus

``createuser`` asks for the password rather than taking it on its command line, where
``ps`` would show it. ``opus`` is this guide's name for both; ``OPUS_DB_USER`` and
``OPUS_DB_DATABASE`` in ``deploy.env`` say which you chose. OPUS sends and reads its text
as UTF-8, which is why the database is created in that encoding; ``template0`` is the
template that lets ``createdb`` choose it. A database that already exists and belongs to
another account serves as well, given::

    GRANT CREATE ON DATABASE <database> TO <account>;

since every import creates a schema in it. A second server
(``OPUS_PEER_DB_HOST``) has the same database and the same account, with the same
password.

**How the account connects.** The web application, the import and the deploy scripts
all connect as ``OPUS_DB_USER`` to ``OPUS_DB_HOST`` and give its password. With
``localhost`` they connect over TCP, which the server's ``pg_hba.conf`` as Ubuntu 24.04
packages it lets in by password (``scram-sha-256``). With a socket directory, such as
``/var/run/postgresql``, they connect over the Unix-domain socket, which that
``pg_hba.conf`` lets in only by ``peer`` authentication: as a Unix account of the
database account's own name, whatever the password. To connect through the socket, add
a line for the account above the ``local all all peer`` line of the server's
``pg_hba.conf`` (``SHOW hba_file`` names it) and reload the server::

    local   opus   opus   scram-sha-256

    sudo systemctl reload postgresql

A second server is reached over the network, which the packaged configuration does not
accept: it listens on ``localhost`` alone (``listen_addresses``), and its
``pg_hba.conf`` lets in TCP only from the machine's own addresses. Such a server needs
``listen_addresses`` to include an address the first machine reaches, and a ``host``
line for the account from the first machine's address, ``scram-sha-256``.

**The account owns everything OPUS stores**, because the account that creates a schema
owns it and every table in it, and on a second server the copy belongs to the account
that loads it, the same one. That matters to searches: after it stores the results of a
large search, the application has PostgreSQL refresh the planner's statistics of
``search_results``, which PostgreSQL 16 lets only the table's owner, the database's owner
or a superuser do. For any other account the server answers with a warning and skips the
refresh, and the requests that follow a large search are planned badly and answered
slowly. An installation whose web application connects as another account gives
that account ``USAGE`` on each schema it serves (``GRANT USAGE ON SCHEMA <schema> TO
<user>``), without which it reaches no table in the schema whatever it is given on the
tables, and gives it again on every schema that replaces one: a new schema carries
none of the grants of the one before it.

**Give the account a statement timeout**, with ``ALTER ROLE <user> SET
statement_timeout = '<duration>'``. It is part of deploying OPUS on PostgreSQL, and
:ref:`user_guide_database_server_time_limit` describes it beside how a statement's time
is limited on MySQL. PostgreSQL matches a regular expression for as long
as the pattern takes, so without a limit a search on a pathological pattern occupies a
database connection for as long as that is. The duration is the service's to choose. It
has to exceed the longest request the service means to answer, and storing a large
search's results is the longest statement the application sends. The limit reaches the
web application because its connection asks only for its schema as it connects, so its
sessions take the account's settings. The import connects as the same account when the
deploy scripts run it, and is not held to the limit: its connection asks for no
statement timeout as it connects, and a setting asked for there outranks the account's
and the database's, so an index build or a bulk load that runs longer than a search may
complete. Copying a schema to a second server is not held to it either: ``pg_dump``
and the script ``pg_restore`` writes each set ``statement_timeout`` to 0 first, and
``load_db.sh`` does as well before it gathers the copy's statistics.

.. _user_guide_installation_postgresql_replace:

**Replacing a schema in place.** The scripts never do this: every import makes a schema
of its own, and ``load_db.sh`` refuses to load over a schema the second server already
has, saying how to replace it. Replacing a schema the site serves, under the same name,
has two costs that a switch to a new name does not:

- **The cached answers of the old rows have to be retired.** The cache keys name the
  database and the schema, not the rows in them, so a schema replaced under the same
  names would answer from what the old schema's searches cached. Stop every worker
  process before the schema is dropped, and keep them stopped until the cache is empty:
  a request still running could otherwise store an answer from the old rows after the
  cache was emptied. Empty the shared cache by restarting the memcached that
  ``cache_location`` names, on the machine it runs on. A deploy restarts the unit
  ``OPUS_CACHE_SERVICE`` names on its own machine and no other, so a memcached on
  another machine is restarted there.
  ``python -m opus_app.clear_django_cache`` does not stand in for the restart here: it
  ends the same way whether or not it emptied memcached, so it cannot show that the old
  rows' answers are gone. Then start the workers, and warm the common searches
  (:ref:`user_guide_deployment_warm_search`).
- **The sessions and carts stored in the schema go with it.** They cannot be had back
  from the schema that replaces it, which holds what its source held. A deploy to a new
  schema carries them over (:ref:`user_guide_deployment_carry_over`), which is the way
  to replace the data when users' carts have to outlast it.

.. _user_guide_installation_import_brands:

What an import does on each brand
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The import sends every statement in the form of the brand it writes. None of these
differences changes what an import of the holdings holds:

- **Foreign keys while a bundle is imported.** On MySQL the import turns its session's
  foreign key checks off while it writes a bundle's rows. PostgreSQL's setting for
  that is one an ordinary account may not change, so there they stay checked, and a
  parent table's rows are written before the rows of a table that refers to them.
- **Foreign keys added at finalization.** On MySQL finalization adds each foreign key
  with the checks off, so the key does not read the rows already there, and the
  validation step checks each row's ``obs_general`` row instead. On PostgreSQL a foreign
  key is added checked: a row that names no parent fails the step that adds the key.
- **Text holding a NUL character** is written on MySQL and refused on PostgreSQL, whose
  text values cannot hold one.
- **The ids' ceilings** are the largest values of the integer types that hold them:
  65,535 for a mult id and 4,294,967,295 for an observation id on MySQL, whose types
  are unsigned, and 32,767 and 2,147,483,647 on PostgreSQL, whose types are signed.
  ``obs_files.size`` is an ``int unsigned`` on MySQL and a ``bigint`` on PostgreSQL.
- **A name the import gives an index, a key or a sequence** that would be longer than
  PostgreSQL's 63 bytes is cut there and ends in a digest, so that two cut names stay
  distinct.
- **The bulk load** of ``[import] bulk_load`` is ``LOAD DATA LOCAL INFILE`` on MySQL,
  from a scratch file in ``[import] scratch_dir``, which needs the server's
  ``local_infile`` (:ref:`user_guide_database_server_settings_mysql`). On PostgreSQL it
  is ``COPY ... FROM STDIN``, which needs no file, no setting and no privilege beyond
  inserting rows, so ``scratch_dir`` is unused.
- **The index builds** of finalization sort, on MySQL, in the server's temporary
  directory or in ``[import] server_tmpdir``, within sort memory the import sizes from
  the buffer pool, and the import estimates each build's temporary space. On PostgreSQL
  a build sorts within the server's own ``maintenance_work_mem`` and with up to its own
  ``max_parallel_maintenance_workers``, which the import does not raise, and the import
  makes no estimate of a build's temporary space, so ``server_tmpdir`` is unused
  (:ref:`user_guide_database_server_settings_postgresql`).
- **The end of an import**, ``--analyze-tables``, settles each observation and mult table
  for reading. On MySQL it runs ``ANALYZE TABLE``, which recomputes the table's key
  distribution. On PostgreSQL it runs ``VACUUM (ANALYZE)``, which recomputes the table's
  statistics and marks its pages all-visible, so that a search the server can answer
  from an index alone reads only the index; it waits for no lock a search or a write
  holds
  (:ref:`user_guide_database_server_planner_statistics`).

.. _user_guide_installation_bootstrap:

Step 1: the environment the scripts come from
---------------------------------------------

The deploy scripts are part of ``rms-opus``, so installing them means installing the
distribution once, by hand, into an environment of its own::

    # The installation root has to exist and belong to the OPUS account. Everything
    # underneath it, the scripts create.
    sudo install -d -o opus -g opus -m 755 /opt/opus

    # From here on, everything is run as that account.
    sudo -u opus -i

    python3.12 -m venv /opt/opus/deploy_venv
    source /opt/opus/deploy_venv/bin/activate
    python -m pip install --upgrade pip
    python -m pip install "rms-opus==<release>"

``opus`` there is the account from the prerequisites, and ``<release>`` the release you
are deploying. This environment runs the scripts and connects to no database, so it is
the distribution alone, with neither brand's driver; each installation the scripts build
takes its brand's extra.

**To install a revision with no release** -- a branch under review, a tag or a commit --
name it in place of the release. Here pip is run by hand, so it takes pip's full direct
reference to the repository; for a branch named ``my-branch``::

    python -m pip install "rms-opus @ git+https://github.com/SETI/rms-opus.git@my-branch"

pip builds it from a clone, so the server needs ``git`` and access to GitHub. Every script
below takes the short form, ``@`` and the same name -- ``@my-branch`` -- wherever it shows
``==<release>``, and builds that direct reference from it
(:ref:`user_guide_deployment_revision`)::

    ./import_and_deploy/run_full_opus_import.sh @my-branch

**This environment does not serve anything.** It exists so that the scripts have commands
to run; the installations that serve and import are built by the scripts under
``staged/``. Its path is what ``OPUS_DEPLOY_VENV`` names in ``deploy.env`` below, and
every script activates it for itself -- so a deploy runs the same way from a shell, from
``cron`` and under ``nohup``, and this is the only time it is activated by hand.

Installing the distribution puts these commands on the path. The deploy scripts run most
of them for you; they are listed because the scripts' output names them, and because a
partial import or a one-off report is run directly:

.. list-table::
   :header-rows: 1
   :widths: 32 68

   * - Command
     - What it does
   * - ``opus_deploy_scripts``
     - Writes out the deploy chain. The next step.
   * - ``opus_import``
     - The import pipeline: reads the PDS holdings and builds the OPUS database.
   * - ``opus_import_all``
     - Runs a whole full-holdings import: registers every bundle set, in order, imports
       them with one or more importers it starts, tracks and restarts, and runs the
       steps that finish the database. Its steps also run one at a time, so that another
       computer can join an import; it erases a database only with ``--scorched-earth``.
       This is what an import deploy runs.
   * - ``opus_manage``
     - Administers the web application -- creating its tables, gathering its static
       files, checking that its configuration works, and pruning its stored searches
       (:ref:`user_guide_deployment_prune`). A deploy runs it too.
   * - ``opus_config_template``
     - Writes out the annotated template of the file OPUS itself reads. On a server the
       deploy generates that file, so this is for reading rather than for filling in;
       see :ref:`user_guide_installation_configuring`.
   * - ``opus_log_analyzer``
     - Turns the web server's access logs into reports on how the site is being used.
   * - ``opus_error_analyzer``
     - The same for the error log.

Every one of them, except ``opus_config_template`` and ``opus_deploy_scripts``, reads the
configuration file named by ``OPUS_CONFIG``. The scripts export it; running one of these
commands yourself means naming the installation whose configuration you mean.

.. _user_guide_installation_scripts:

Step 2: writing out the deploy scripts
--------------------------------------

::

    opus_deploy_scripts --directory /opt/opus/deploy

That writes the scripts, a ``deploy.env.template`` to copy in the next step, a
``CHAIN_VERSION`` file recording the release they came from, and a plain-text
``README.txt`` holding the short version of this chapter -- so the instructions are
beside the scripts on the server, readable with ``less``, rather than only here.

**Write them outside every installation, and run them from there.** A deploy installs a
new ``rms-opus``, and these scripts are part of ``rms-opus``: a copy living inside an
installation being replaced would be rewritten while bash was still reading it. The
filled-in settings go beside them for the same reason -- credentials do not belong in a
directory a deploy replaces.

Being part of the distribution, the chain *changes* with it. Upgrading a server therefore
starts by bringing this directory up to the release being deployed, with one of the
scripts it contains -- :ref:`the first command of every upgrade
<user_guide_deployment_refresh>`.

.. _user_guide_installation_deploy_env:

Step 3: ``deploy.env``, the one file you fill in
------------------------------------------------

Everything about *this* server is in one file: where to install, which account to run as,
which database to connect to and as whom, where the holdings are, what the site calls
itself, and what to do with a finished database. Nothing in the scripts assumes a value
for any of it -- no host name, no URL, no path -- so the same chain runs on any server
that fills this in.

::

    cd /opt/opus/deploy
    install -d -m 700 secrets
    install -m 600 deploy.env.template secrets/deploy.env
    # ... then fill in every <PLACEHOLDER>.

**Both modes are set as the thing is created rather than afterwards**, and ``install``
rather than ``mkdir`` and ``cp`` is what does that: ``mkdir`` applies the caller's umask,
so under a permissive one the directory is created world-writable. The scripts read this
file with ``source``, i.e. they *run* it as shell code with the deploy account's
privileges, so another local account able to write it is another local account running
your deploys. It holds a database password and Django's secret key, and ``secrets/`` is
git-ignored.

It is shell syntax: ``VAR=value``, no spaces around the ``=``, and quote any value
containing a space.

.. list-table::
   :header-rows: 1
   :widths: 34 66

   * - Variable
     - Meaning
   * - ``OPUS_DIR``
     - The installation root: any directory the OPUS account owns, ``/opt/opus`` in this
       chapter. It has to exist; the scripts create everything underneath it.
   * - ``OPUS_DEPLOY_VENV``
     - The environment from step 1, which the scripts' own commands come from. Every
       script activates it for itself. It is not one of the installations under
       ``staged/``: those are what a deploy builds, and it deactivates this one before
       activating the installation it has just built.
   * - ``OPUS_USER``
     - The Unix account OPUS runs as, and the account every script has to be run as.
       Everything a deploy creates belongs to whoever ran it, including an ``opus.toml``
       at mode 0600, so a deploy run as anyone else builds an installation the web
       server cannot read. The scripts refuse rather than letting that reach the switch.
   * - ``OPUS_DB_BRAND``
     - *Has a default.* The brand of database server, ``MySQL`` or ``PostgreSQL``;
       ``MySQL`` unless this names the other. It is written into every ``opus.toml`` the
       deploy generates, it decides whether an installation is built with the
       PostgreSQL driver, and it decides how ``database/`` copies a database to a second
       server. Any other value is refused.
   * - ``OPUS_DB_HOST``
     - The database server this installation connects to, usually ``localhost``. On
       PostgreSQL a directory, beginning with a slash, names the directory of the
       server's Unix-domain socket instead, such as ``/var/run/postgresql``, where the
       server's ``pg_hba.conf`` has to let the account in by its password
       (:ref:`user_guide_installation_postgresql`).
   * - ``OPUS_DB_DATABASE``
     - *PostgreSQL only*, and required there: the PostgreSQL database that holds the
       OPUS schemas, on ``OPUS_DB_HOST`` and, under the same name, on
       ``OPUS_PEER_DB_HOST``. It has to exist, and ``OPUS_DB_USER`` needs to create
       schemas in it (:ref:`user_guide_installation_postgresql`). At most 63 bytes, the
       longest name PostgreSQL keeps whole; the scripts refuse a longer one. Empty on
       MySQL, which does not read it.
   * - ``OPUS_DB_USER``, ``OPUS_DB_PASSWORD``
     - The account the import pipeline and the web application connect as, and the one
       ``dump_db.sh`` and ``load_db.sh`` connect as. On MySQL it needs most privileges,
       including creating and dropping tables and views (``CREATE VIEW``, since
       ``obs_general`` is a view), and ``SHOW VIEW``, without which ``dump_db.sh`` cannot
       dump that view for a second server. On PostgreSQL it needs to create schemas in
       ``OPUS_DB_DATABASE``, and owns each schema it creates.
   * - ``OPUS_SECRET_KEY``
     - Django's signing key: unique to this server, and secret.
   * - ``PDS3_HOLDINGS_DIR``, ``PDS4_HOLDINGS_DIR``
     - The two holdings roots, which have to end in directories named ``holdings`` and
       ``pds4-holdings`` -- a symbolic link of that name serves. The scripts check the
       names, and that ``volumes/`` and ``bundles/`` exist under them.
   * - ``LAST_BLOG_UPDATE_FILE``, ``NOTIFICATION_FILE``
     - The two files of site content the interface displays. Neither has to exist -- an
       absent one means there is nothing to show.
   * - ``OPUS_DEBUG``
     - Django's ``DEBUG``, as the unquoted ``true`` or ``false`` TOML wants. ``false``
       on anything reachable from outside the machine; a staging server is the case for
       ``true``.
   * - ``OPUS_ALLOWED_HOSTS``
     - Every name and address this installation answers to, separated by spaces. Django
       refuses a request whose ``Host`` header is not among them, so a name a proxy or a
       health check reaches it by belongs here as much as the public one -- and so do
       ``127.0.0.1`` and ``localhost``, which is how a smoke test from the server itself
       arrives.
   * - ``OPUS_CACHE_PREFIX``
     - The prefix on this installation's keys in the shared cache. Two installations
       sharing one memcached need different prefixes, or each reads the other's answers.
   * - ``OPUS_CACHE_LOCATION``
     - *Optional.* Where the application reaches memcached, written into ``opus.toml``
       as ``cache_location``: ``host:port``, or ``unix:`` and the socket's absolute
       path for a memcached started with ``-s``. Empty means ``127.0.0.1:11211``. A
       socket has to be one the web server's account can write to.
   * - ``OPUS_IMPORT_WORKERS``, ``OPUS_IMPORT_IMPORTERS``, ``OPUS_IMPORT_CPU_FRACTION``
     - *Optional.* The import's parallelism, written into ``opus.toml``'s ``[import]``
       table as ``workers``, ``importers`` and ``cpu_fraction``: the total of worker
       processes on this computer (``max`` for the ceiling), how many importers share
       them, and the share of the cores the ceiling allows. Empty leaves a key out, and
       its default applies -- for the first two together, **one importer of one worker**,
       the slowest way to import (:ref:`user_guide_deployment_several_importers`).
   * - ``OPUS_PUBLIC_URL``, ``OPUS_PRODUCT_HTTP_PATH``, ``OPUS_VIEWMASTER_URL``,
       ``OPUS_TAR_FILE_URL``
     - What the site calls itself and where it serves things from. They appear in what
       the API returns, so they are the URLs a user's browser has to be able to reach
       rather than any internal address. The last one is joined directly to a file name
       and needs a trailing slash.
   * - ``OPUS_DB_DUMP_DIR``
     - *Optional.* Where ``dump_db.sh`` writes a finished database, and where the load
       reads it back: ``mysqldump``'s ``<database>.sql`` on MySQL, and ``pg_dump``'s
       archive of the schema, ``<schema>.dump``, on PostgreSQL. Both a full import and an
       incremental update dump into it.
       **Empty means neither dumps at all** -- a dump of the full holdings is tens of
       gigabytes and hours of writing, so it happens because this names a directory. On
       two servers that copy databases to each other, a directory both can see.
   * - ``OPUS_PYTHON``
     - *Has a default.* The Python each installation's virtualenv is built with,
       ``python3.12`` unless this names another. ``python3`` is whatever the machine
       calls its system Python, which may be older than OPUS supports, so the
       interpreter is named rather than assumed.
   * - ``OPUS_WEB_SERVICE``
     - *Has a default.* The systemd unit running the application's workers, stopped for
       the switch at the end of a deploy and started again after it. ``apache2`` unless
       this names another -- ``httpd`` on Red Hat, or whatever a gunicorn or uWSGI unit
       is called.
   * - ``OPUS_CACHE_SERVICE``
     - *Has a default.* The systemd unit holding the shared cache, restarted after the
       switch to empty it. ``memcached`` unless this names another; **empty** if there
       is no shared cache, which skips the restart.
   * - ``OPUS_PEER_DB_HOST``
     - *Optional.* The database server a finished database is copied to, of the brand
       ``OPUS_DB_BRAND`` names and reached by the same account. With a host here,
       an import ends by dumping what it built and loading it there, and an incremental
       update is copied too: it ends by dumping the updated database and loading it there
       under a new name. Empty, the dump stays where it was written. It needs
       ``OPUS_DB_DUMP_DIR``, because the load reads what the dump wrote, and a peer with
       nowhere to dump to is refused before the import rather than after it.
   * - ``OPUS_IMPORT_MAIL_TO``
     - *Optional.* Where to mail the log when an import finishes. Empty sends nothing
       and leaves the log where it was written.

Two checks run before a deploy touches anything, and both name the variable at fault:
``_read_deploy_env.sh`` refuses a required variable that is missing, **empty**, or still
the ``<PLACEHOLDER>`` the template ships -- emptiness as well as absence, because nothing
downstream objects to an empty value, and Django starts perfectly well with no secret key
-- and it refuses to run as any account but ``OPUS_USER``. It refuses as well an
``OPUS_DB_BRAND`` that is neither brand, and the PostgreSQL brand with no
``OPUS_DB_DATABASE``.

.. _user_guide_installation_full_import:

Step 4: the first import
------------------------

::

    cd /opt/opus/deploy
    ./import_and_deploy/run_full_opus_import.sh ==<release>

That one command builds an installation of that release under ``staged/``, points the
``import`` symlink at it, and imports the whole archive into a database of its own named
for the moment it started. It runs **detached**, and prints the log file it is writing
to; with ``OPUS_IMPORT_MAIL_TO`` filled in, it mails that log when it ends.

A full-holdings import with six importers sharing 24 workers, on the Ring-Moon Systems
Node's development workstation with the database server's memory held to 24 GiB,
measured 2,902 seconds on MySQL, **about 48 minutes**, and 2,182 seconds on PostgreSQL,
**about 36 minutes**. It takes longer with fewer, so set the parallelism in
``deploy.env`` before this step (below). What it runs is ``opus_import_all``, the
installed command. It registers every bundle set in order -- Galileo and New Horizons
first, then the rest roughly from the quickest to the slowest -- which fixes each
bundle's number and the ids its observations take. It then starts importers, each
importing the registered bundles, the largest first, until none is left; it tracks
them, and returns the bundle of an importer that dies to the queue and starts another.
Last it runs the four steps that finish the database, the auxiliary tables, the
dictionary, the validation and the schema version row the web application checks for
(:ref:`user_guide_deployment_schema_version`), unless a bundle failed. The order lives in
the release being installed rather than in the scripts, so it cannot disagree with the
code importing.

How much of the computer it uses is ``[import] workers``, the total of worker processes,
divided among ``[import] importers`` importers, which the generated ``opus.toml`` takes
from ``OPUS_IMPORT_WORKERS`` and ``OPUS_IMPORT_IMPORTERS`` in ``deploy.env``. ``workers``
defaults to 1 and the importers are capped at it, so with neither set the import uses
one process (:ref:`user_guide_deployment_several_importers`).

The database is new, so nothing is erased. ``opus_import_all`` erases the OPUS tables of
the database it is pointed at only when given ``--scorched-earth``, and asks first;
without it, running it again after an interruption imports only the bundles that are not
done. ``opus_import_all --dry-run`` prints what the given arguments would run without
running it. :ref:`dev_guide_import_full_run` describes each step and is the reference
for every ``opus_import_all`` option, and ``opus_import_all --help`` lists them. An
option ``opus_import_all`` does not define is passed on to the ``opus_import``
invocations that import -- the erase, the registration and every importer -- and not to
the ones that finish the database or return bundles to the queue. Those read the
holdings too, at the roots the configuration names, so a holdings option given to the
importers does not reach them.

The argument is a **PEP 440 version specifier** appended to the distribution name:
``==<release>`` for a particular release, omitted for the newest. ``@`` and a git branch,
tag or commit installs that revision instead (:ref:`user_guide_deployment_revision`). Give this step and
step 5 the same one -- they install ``rms-opus`` separately, so leaving it off both
means "the newest release" twice, which is two different releases if one is published
in between.

**Read the log rather than the exit status.** Several import steps report a failure
through the log and still exit zero, so a clean run is an empty ``ERRORS.log``::

    ls /opt/opus/import_logs/          # one directory per run, newest last
    cat /opt/opus/import_logs/<run>/ERRORS.log
    cat /opt/opus/import_logs/<run>/WARNINGS.log

:ref:`dev_guide_import_verifying` is the longer account of what to look for. The database
the run built is named by the installation ``import`` now points at::

    basename "$(readlink /opt/opus/import)"

**These scripts import the whole archive:** what they run is ``opus_import_all``, which
imports every bundle set. A site that wants
only part of it -- Cassini and nothing else -- runs the pipeline directly instead, and
then deploys the database that produced::

    # A configuration of your own, naming a database of your own. This is the one
    # case where opus.toml is written by hand on a server; the deploy generates the
    # one the site actually serves from.
    opus_config_template
    install -m 600 opus.toml.template /opt/opus/partial.toml
    # ... fill it in: schema = "<database>", a name of your own, and the same paths
    #     deploy.env names -- and on PostgreSQL the brand and the database it names.
    #     This environment needs the brand's driver, from the brand's extra:
    #     python -m pip install "rms-opus[mysql]==<release>" on MySQL, or
    #     python -m pip install "rms-opus[postgresql]==<release>" on PostgreSQL.

    # Each command runs only if the one before it succeeded, so a failed step stops
    # here rather than leaving a database marked ready and deployed. The last line is
    # step 5 as usual, naming that database.
    OPUS_CONFIG=/opt/opus/partial.toml opus_import --do-it-all CASSINI &&
    OPUS_CONFIG=/opt/opus/partial.toml opus_import --import-dictionary &&
    OPUS_CONFIG=/opt/opus/partial.toml opus_import --validate &&
    OPUS_CONFIG=/opt/opus/partial.toml opus_import --write-schema-version &&
    ./import_and_deploy/deploy_new_code_and_database.sh <database> ==<release>

What ``--do-it-all`` takes is a *descriptor*, and several can be given, comma- or
space-separated: a bundle id (``COISS_2002``), a whole bundleset (``COISS_2xxx``), one of
the shorthands for a mission or an instrument (``CASSINI``, ``GALILEO``, ``HST``,
``VOYAGER``, ``NH``, ``COISS``, ``COUVIS`` and their relatives, matched without regard to
case), or ``ALL``. ``--do-it-all`` imports them and then runs ``--finalize``, which
adds the database's indexes, keeps one copy of each observation two bundles share,
deletes the checkbox values no observation holds, and builds the tables that describe the
search form. The three steps after it finish the
database, the last of them what lets the web application serve it, and a direct
invocation is the one path that does not run them for you. ``opus_import --help`` lists
every option and works without a configuration file; :ref:`dev_guide_import_running` is
the complete reference.

.. _user_guide_installation_first_deploy:

Step 5: the first deploy
------------------------

::

    ./import_and_deploy/deploy_new_code_and_database.sh <database> ==<release>

The argument is the database from step 4. This builds the installation that will serve --
its own virtualenv, its own ``rms-opus``, a generated ``opus.toml`` naming that database,
and the ``wsgi.py`` symlink -- creates the web application's own tables, gathers the
static files, rebuilds the dictionary and the auxiliary tables, and only then switches:
the ``deployed`` symlink is moved onto it with a single rename, the cache is emptied, and
the workers are started again. **The workers are stopped for that switch alone**, not for
the build, so the site goes on serving what it was serving until the moment it changes.

It asks for your ``sudo`` password at the start rather than at the end, so that a build
does not sit waiting on a prompt nobody is watching.

Step 6: the web server
----------------------

Point a web server at ``/opt/opus/deployed/wsgi.py``, once. Every later deploy moves that
symlink rather than the web server's configuration, so this is the one step that is never
repeated. :ref:`user_guide_web_server` has the worked Apache and nginx configurations,
and the three things any of them has to arrange.

.. _user_guide_installation_smoke:

Checking the installation
-------------------------

Four checks, in increasing order of what they prove::

    # 1. The deploy switched. This is what the web server is serving.
    readlink /opt/opus/deployed

    # 2. The configuration that installation generated is valid, and the database it
    #    names can be opened. --database default is what opens the connection.
    OPUS_CONFIG=/opt/opus/deployed/opus.toml \
        /opt/opus/deployed/opus_venv/bin/opus_manage check --database default

    # 3. The application starts under a WSGI server. gunicorn is not an OPUS
    #    dependency -- install it into that installation for this check, or use
    #    whichever server you deploy. Do not test this one in a web browser: it
    #    serves no static files, so the interface will not work.
    /opt/opus/deployed/opus_venv/bin/python -m pip install gunicorn
    OPUS_CONFIG=/opt/opus/deployed/opus.toml \
        /opt/opus/deployed/opus_venv/bin/gunicorn --bind 127.0.0.1:8001 \
        opus_app.wsgi:application

    # 4. It answers, with data. 127.0.0.1 has to be in OPUS_ALLOWED_HOSTS, or Django
    #    replies 400 however well the application and the database are working.
    curl -s 'http://127.0.0.1:8001/api/meta/result_count.json?planet=Saturn'

The same four checks run against a staged installation that is not deployed yet --
substitute ``staged/<that installation>`` for ``deployed`` -- which is how a new database
is exercised before the public site is switched to it. See
:ref:`user_guide_deployment_runbook`.

If the third fails on an import error rather than a configuration one, the usual cause is
that ``OPUS_CONFIG`` did not reach the process; see :ref:`user_guide_web_server`.

.. _user_guide_installation_configuring:

The configuration file OPUS reads
---------------------------------

OPUS itself reads one TOML file, named by the ``OPUS_CONFIG`` environment variable, and
there is **no default location** for it: a machine hosting several installations gives
each one its own file, and a process that guessed would quietly serve or overwrite a
neighbor's database.

**On a server the deploy writes that file**, one per installation, from the ``deploy.env``
values above, at mode 0600 inside the installation it belongs to. So this section is here
to be read rather than filled in: **do not hand-edit ``opus.toml`` on a deployed server**,
because the next deploy generates it again. Change ``deploy.env`` and run a deploy.

The four tables below are what a generated file contains, and what OPUS validates as it
reads it: an unknown key, a missing key, or a value of the wrong type is reported with
the table and the key at fault rather than failing later somewhere else. A misspelled key
is an **error**, not something silently ignored. A key marked optional may be left out
entirely.

``[database]``
~~~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 22 14 64

   * - Key
     - Required
     - Meaning
   * - ``brand``
     - optional
     - ``"MySQL"`` or ``"PostgreSQL"``. Default ``"MySQL"``. The deploy writes the brand
       ``OPUS_DB_BRAND`` names. It selects both the import pipeline's backend and the
       Django database engine, and each runs on either brand: ``opus_import`` connects to
       that brand's server, creates the OPUS database if it is absent -- on MySQL the
       database ``schema`` names, on PostgreSQL the schema ``schema`` names in
       ``database`` -- and sends every statement, its steps' own queries included, in that
       brand's form (:ref:`user_guide_installation_import_brands`). Each brand's
       driver comes with the distribution's extra of that brand, ``rms-opus[mysql]`` or
       ``rms-opus[postgresql]``, and the deploy installs the one the brand names.
   * - ``host``
     - yes
     - The host the OPUS schema lives on. From ``OPUS_DB_HOST``.
   * - ``database``
     - with PostgreSQL
     - The database a PostgreSQL connection opens, which with the ``"PostgreSQL"`` brand
       must be given, must not be empty and must be at most 63 bytes of UTF-8, the
       longest name PostgreSQL keeps whole; the loader refuses the file otherwise. MySQL
       ignores this and connects to ``schema`` instead. Default ``""``. From
       ``OPUS_DB_DATABASE``.
   * - ``schema``
     - yes
     - The namespace the OPUS tables live in -- the database name under MySQL, and under
       PostgreSQL the schema in ``database`` that the web application's connection puts
       on its search path, which with the ``"PostgreSQL"`` brand must not be empty, must
       be at most 63 bytes of UTF-8 and must not be ``$user``, which PostgreSQL's search
       path reads as the account's name. It is also part of every cache key, which on
       PostgreSQL carries ``database`` as well, the two as one fixed-length digest.
       **This is the key that says which database an installation serves**, and it is
       what a code-only deploy reads out of the installation it is replacing.
   * - ``user``, ``password``
     - yes
     - The database account, from ``OPUS_DB_USER`` and ``OPUS_DB_PASSWORD``.

**Serving from either brand** needs nothing written by hand: every ``opus.toml`` the
deploy generates names the brand ``OPUS_DB_BRAND`` gives and the schema, and on
PostgreSQL the database ``OPUS_DB_DATABASE`` gives, and every installation it builds has
the brand's driver. :ref:`user_guide_installation_database` is the server, the account
and the database the deploy expects.

``[paths]``
~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 26 12 62

   * - Key
     - Required
     - Meaning
   * - ``pds3_holdings``, ``pds4_holdings``
     - yes
     - The roots of the two holdings trees.
   * - ``opus_log_file``
     - yes
     - The file the web application logs to. **Its directory must already exist**: the
       application opens the file during startup, so a missing directory stops it rather
       than degrading it. The deploy creates ``opus_logs/`` under ``OPUS_DIR``.
   * - ``import_log_dir``
     - yes
     - Where the import pipeline writes ``WARNINGS.log`` and ``ERRORS.log``. Must exist.
       An import deploy makes a directory per run under ``import_logs/``.
   * - ``tar_dir``, ``manifest_dir``
     - yes
     - Where zipped cart files and their manifests are built. Both are joined directly
       to a file name, so **both need a trailing slash**.
   * - ``last_blog_update_file``, ``notification_file``
     - yes
     - Two files of site content maintained outside the repository. Neither has to exist
       -- an absent one simply means there is nothing to show.
   * - ``static_root``
     - **optional**
     - Where ``collectstatic`` gathers the static files. A development installation
       leaves it out, because it never runs ``collectstatic``, and Django's own default
       applies. A deploy always sets it.
   * - ``opus_static_root``
     - yes
     - Where the help pages' PDF renderer reads assets from. On a server this is the
       same directory as ``static_root``; in a development installation it points into
       the checkout.

``[django]``
~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 30 12 58

   * - Key
     - Required
     - Meaning
   * - ``secret_key``
     - yes
     - Django's signing key. It must be unique to this installation and secret.
   * - ``debug``
     - yes
     - **Never true on anything reachable from outside the machine.**
   * - ``allowed_hosts``
     - yes
     - The hosts and addresses Django will serve, as an array. The generator builds it
       from the space-separated ``OPUS_ALLOWED_HOSTS``.
   * - ``cache_server_prefix``
     - yes
     - Prepended to every cache key, which is what lets several OPUS installations share
       one memcached without colliding.
   * - ``cache_location``
     - optional
     - The memcached the web application caches in, as ``"host:port"``, or as
       ``"unix:"`` and an absolute path for a memcached listening on a Unix socket.
       Default ``"127.0.0.1:11211"``, memcached's own port on the same machine. A
       generated file contains it only when ``OPUS_CACHE_LOCATION`` names one.
   * - ``conn_max_age``
     - optional
     - How many seconds each web worker thread keeps its database connection open across
       requests. Default ``300``; ``0`` opens and closes a connection for every request.
       A database on another host is where this matters most, since every new connection
       there costs network round trips and, under TLS, a handshake.
   * - ``conn_health_checks``
     - optional
     - Whether a kept database connection is checked before a request reuses it, and
       replaced if the server has dropped it. Default ``true``.
   * - ``search_build_timeout``
     - optional
     - How many seconds a request waits while another web worker stores the results of
       the same search, before it gives up and answers with a 500. Default ``270``.
       **Keep it at least 30 seconds below the web server's worker timeout** --
       gunicorn's ``--timeout``, uWSGI's ``harakiri``, Apache's ``Timeout``
       (:ref:`user_guide_web_server`): if the web server kills a worker partway through
       storing a search's results, nothing is stored, and the next request has to start
       over. A generated file never contains it.
   * - ``search_results_max_rows``
     - optional
     - The rows ``opus_manage prune`` cuts the ``search_results`` table down to unless
       its ``--max-rows`` says otherwise, removing the least recently used searches
       first. Default ``50000000``. :ref:`user_guide_deployment_prune` says how to size
       it. A generated file never contains it.
   * - ``public_url``
     - yes
     - This installation's public URL, used by the citation page.
   * - ``product_http_path``
     - yes
     - The root URL data products are retrieved from.
   * - ``viewmaster_url``
     - yes
     - The root URL of the Ring-Moon Systems Node's file browser, which the Details tab
       links into.
   * - ``tar_file_url``
     - yes
     - The root URL zipped cart files are retrieved from. Joined directly to a file
       name, so it **needs a trailing slash**.
   * - ``log_file_level``, ``log_console_level``
     - optional
     - Defaults ``"INFO"``.
   * - ``log_django_level``
     - optional
     - Default ``"WARNING"``.
   * - ``log_api_calls``
     - optional
     - A level name to log every API call at, or false. Default false.
   * - ``fake_api_delays``
     - optional
     - Fault injection; see :ref:`dev_guide_webapp_running`. A generated file never
       contains it.
   * - ``fake_error404_probability``, ``fake_error500_probability``
     - optional
     - The same. Defaults 0.

``[import]``
~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 26 12 62

   * - Key
     - Required
     - Meaning
   * - ``log_file``, ``debug_log_file``
     - yes
     - The import pipeline's own logs. Their directory must already exist.
   * - ``bulk_load``
     - optional
     - Whether observation rows are bulk loaded rather than written with ``INSERT``
       statements: on MySQL with ``LOAD DATA LOCAL INFILE`` from a scratch file, and on
       PostgreSQL with ``COPY ... FROM STDIN``. Default ``true``; on MySQL the import
       falls back to ``INSERT`` statements on its own when the server refuses local
       files. See :ref:`dev_guide_import_db_bulk_load`.
   * - ``scratch_dir``
     - optional
     - Where the bulk load writes its scratch files on MySQL. Default: the system
       temporary directory. A large table's load writes gigabytes, so point it at disk
       where the system temporary directory is memory-backed. PostgreSQL's load writes
       no file, and does not read it.
   * - ``transaction_rows``
     - optional
     - The most rows one bulk load writes in one transaction, a whole number of at
       least 1. Default ``100000``. Lowering it shortens each transaction, so a killed
       import rolls back faster and the server holds less undo at once; raising it means
       fewer statements and commits.
   * - ``workers``
     - optional
     - How many processes compute an index's observations: a whole number of at least
       1, or ``"max"`` for the ceiling below. Default ``1``, the import's own process;
       more forks a pool of that many for each index. The tables and the log come out the
       same whatever the count. ``opus_import --workers`` replaces it for one run. See
       :ref:`dev_guide_import_running_parallelism`.
   * - ``worker_rows``
     - optional
     - The index rows one worker task covers, a whole number of at least 1. Default
       ``500``. An index with fewer rows is computed in the import's own process. Smaller
       tasks keep every worker busy closer to the end of an index; larger ones spend less
       on handing tasks out.
   * - ``index_workers``
     - optional
     - How many tables the import's finalization builds indexes on at once, each over a
       connection of its own: a whole number of at least 1, or ``"max"`` for the ceiling
       below. Default ``1``. The database server does the work, so raise it only when the
       server has cores to spare beyond whatever else shares its computer. See
       :ref:`dev_guide_import_steps_create_indexes`.
   * - ``cpu_fraction``
     - optional
     - The share of the cores the ceiling allows, greater than 0 and at most 1. Default
       ``0.75``. The ceiling is ``max(1, floor(cores * cpu_fraction))``, where cores is
       the number the import may run on, counted when it starts, and a ``workers`` or
       ``index_workers`` above it is lowered to it.
   * - ``server_tmpdir``
     - optional
     - A directory on the database server's host, writable by ``mysqld``, where the
       server sorts the indexes finalization builds. It names a path on the server, not
       on the computer running the import, and setting it needs an account that may set
       restricted session variables. Default: the server's own setting. MySQL alone
       reads it; PostgreSQL sorts within its own settings
       (:ref:`user_guide_installation_import_brands`).
   * - ``importers``
     - optional
     - How many importers ``opus_import_all`` starts on this computer, a whole number of
       at least 1. Default ``4``. It is capped at the total of workers (``workers``, or
       ``opus_import_all --workers``), which is divided among them; ``opus_import_all
       --importers`` replaces it for one run. See
       :ref:`user_guide_deployment_several_importers`.
   * - ``stall_warning_minutes``
     - optional
     - How long an importer that is alive may go without committing any rows before
       ``opus_import_all`` reports it as stalled, a whole number of at least 1. Default
       ``30``. A stalled importer is reported, never stopped.
   * - ``status_interval_minutes``
     - optional
     - How often ``opus_import_all`` writes its totals line when its output is not a
       terminal, as under ``nohup``, a whole number of at least 1. Default ``5``.

Where to go next
----------------

:ref:`user_guide_database_server`
    The settings of a MySQL or PostgreSQL server that matter to OPUS, and sizing the
    server's memory.

:ref:`user_guide_installation_database`
    What a MySQL or PostgreSQL server needs, and what an import does on each.

:ref:`user_guide_web_server`
    Putting Apache or nginx in front of it.

:ref:`user_guide_deployment`
    Upgrading the server, replacing the database, and what must always happen after an
    import.

:ref:`dev_guide_import_running`
    Every import option.

The whole template
------------------

``opus_config_template`` writes this file, and it is what a generated ``opus.toml`` is a
filled-in version of. It documents every key, and it is reproduced here -- included from
the distribution rather than retyped, so the two cannot drift -- so that the file can be
read before anything is installed. A **development** installation is where you copy and
fill it in by hand; see :ref:`dev_guide_environment`.

.. literalinclude:: ../src/opus_config/opus.toml.template
   :language: toml
   :caption: opus.toml.template

API reference
-------------

:doc:`api_opus_config`, :doc:`api_opus_import`
