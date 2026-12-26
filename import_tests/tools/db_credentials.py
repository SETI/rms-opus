"""Where the mini-holdings suite finds a database server to import into.

The suite and the golden generator both ask this module, so a golden is regenerated
against the server the suite is checked against rather than whichever one a second set of
defaults happened to name.

Two sources, in order, and a default under both. ``OPUS_TEST_DB_HOST``,
``OPUS_TEST_DB_USER``, ``OPUS_TEST_DB_PASSWORD``, ``OPUS_TEST_DB_BRAND`` and
``OPUS_TEST_DB_DATABASE`` name a server for the suite alone, which is what the CI job
sets: its MySQL is a service container holding nothing else. With none of them set, the
credentials come out of the ``[database]`` table of the configuration file ``OPUS_CONFIG``
names -- which every run of the suite already has, because ``pytest-django`` configures
Django from that file at collection, so pointing the suite at a developer's own server
costs no second set of variables.

Only the host, user, password, brand and database are read from that file. The schema it
names is not: a run imports into schemas of its own, named by
`import_tests.tools.fixture_layout`, and drops every one of them when the session ends,
so an installation's own data is never what a run writes to or drops.

The brand is what every module of the suite runs on: the import runs it starts, the
database objects it opens (`open_import_db`), and its own statements
(`import_tests.tools.brand_sql`).
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from import_tests.tools.golden_io import DatabaseCredentials
from opus_config import DATABASE_BRANDS, OPUS_CONFIG_ENV_VAR, ConfigError, load_config
from opus_import import importdb

if TYPE_CHECKING:
    from opus_import.importdb.super import ImportDBSuper

#: Where the suite reads a server of its own from.
HOST_ENV_VAR = 'OPUS_TEST_DB_HOST'
USER_ENV_VAR = 'OPUS_TEST_DB_USER'
PASSWORD_ENV_VAR = 'OPUS_TEST_DB_PASSWORD'
BRAND_ENV_VAR = 'OPUS_TEST_DB_BRAND'
DATABASE_ENV_VAR = 'OPUS_TEST_DB_DATABASE'

#: Every variable of the environment's set, which is read whole or not at all.
ENV_VARS = (HOST_ENV_VAR, USER_ENV_VAR, PASSWORD_ENV_VAR, BRAND_ENV_VAR, DATABASE_ENV_VAR)

#: What it falls back to when neither the environment nor a configuration file says. The
#: host is an address rather than ``localhost`` on purpose: MySQLdb reads ``localhost`` as
#: a request for a Unix socket, which exists on a developer's machine and not beside a CI
#: service container.
DEFAULT_HOST = '127.0.0.1'
DEFAULT_USER = 'root'
DEFAULT_BRAND = 'MySQL'


def _environment_brand() -> str:
    """Return the brand `BRAND_ENV_VAR` names, in its spelling in `DATABASE_BRANDS`.

    The variable is matched in any case, as the configuration file's ``brand`` is, so
    every consumer of the credentials sees one spelling.

    Returns:
        The brand, or `DEFAULT_BRAND` when the variable is not set.

    Raises:
        ConfigError: If the variable names no brand of `DATABASE_BRANDS`.
    """
    value = os.environ.get(BRAND_ENV_VAR, DEFAULT_BRAND)
    for brand in DATABASE_BRANDS:
        if value.upper() == brand.upper():
            return brand
    accepted = ', '.join(DATABASE_BRANDS)
    raise ConfigError(f'{BRAND_ENV_VAR} must be one of {accepted}, in any case, not {value!r}')


def resolve_credentials() -> DatabaseCredentials:
    """Return how to reach the database server a run imports into.

    The variables are read as a set rather than one at a time: if any of them is set, the
    environment is what describes the server and the others take their defaults. Reading
    them individually would pair one server's user with another server's password on a
    machine that has both a configuration file and one of the variables exported.

    Returns:
        The credentials the environment names; the ones the ``OPUS_CONFIG`` file holds,
        when the environment names none; or `DEFAULT_HOST` and `DEFAULT_USER` with no
        password, when there is no configuration file either. The brand is
        `DEFAULT_BRAND` and the database empty unless a source names them. Either source's
        brand is given in its spelling in `DATABASE_BRANDS`, whatever case it was written
        in.

    Raises:
        ConfigError: If `BRAND_ENV_VAR` names no brand of `DATABASE_BRANDS`; or if no
            test variable is set and the file ``OPUS_CONFIG`` names cannot be read or
            does not match the schema. That variable is what the run was pointed at, so a
            file that cannot be read is an error rather than a reason to fall back to a
            server nobody named.
    """
    if any(name in os.environ for name in ENV_VARS):
        return DatabaseCredentials(
            host=os.environ.get(HOST_ENV_VAR, DEFAULT_HOST),
            user=os.environ.get(USER_ENV_VAR, DEFAULT_USER),
            password=os.environ.get(PASSWORD_ENV_VAR, ''),
            brand=_environment_brand(),
            database=os.environ.get(DATABASE_ENV_VAR, ''),
        )
    config_file = os.environ.get(OPUS_CONFIG_ENV_VAR)
    if config_file:
        database = load_config(config_file).database
        return DatabaseCredentials(
            host=database.host,
            user=database.user,
            password=database.password,
            brand=database.brand,
            database=database.database,
        )
    return DatabaseCredentials(host=DEFAULT_HOST, user=DEFAULT_USER, password='')


def open_import_db(credentials: DatabaseCredentials, schema: str, **options: Any) -> ImportDBSuper:
    """Open the pipeline's own database object on a schema, on the credentials' brand.

    Parameters:
        credentials: How to reach the server.
        schema: The schema, which the object creates if it is absent.
        **options: The further keyword arguments of `opus_import.importdb.get_db`.

    Returns:
        The database object. The caller closes it.
    """
    return importdb.get_db(
        credentials.brand,
        credentials.host,
        credentials.database,
        schema,
        credentials.user,
        credentials.password,
        **options,
    )
