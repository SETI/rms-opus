"""Tests for the server the mini-holdings suite imports into.

`import_tests.tools.db_credentials` decides which database server ``pytest import_tests``
and the golden generator connect to. Nothing in the import suite itself can pin that
choice: by the time a run exists, the choice has already been made, and a wrong one shows
up as a connection error or -- worse, on a machine that has both servers -- as a run
against something other than what was asked for.

So the rules live here, in the holdings-free run, where the environment can be varied
without a database being reachable at all. `import_tests` is importable because
pytest-django puts the directory holding ``manage.py`` on ``sys.path`` at startup.
"""

from pathlib import Path
from typing import Any

import pytest

from import_tests.tools import build_run, make_mini_goldens
from import_tests.tools.db_credentials import (
    BRAND_ENV_VAR,
    DATABASE_ENV_VAR,
    DEFAULT_BRAND,
    DEFAULT_HOST,
    DEFAULT_USER,
    ENV_VARS,
    HOST_ENV_VAR,
    PASSWORD_ENV_VAR,
    USER_ENV_VAR,
    resolve_credentials,
)
from import_tests.tools.golden_io import DatabaseCredentials
from opus_config import OPUS_CONFIG_ENV_VAR, ConfigError

#: The ``[database]`` values ``tests/fixtures/opus_ci.toml`` holds, which is the file the
#: configuration cases below are resolved against.
CI_CONFIG_HOST = 'localhost'
CI_CONFIG_USER = 'opus_ci_user'
CI_CONFIG_PASSWORD = 'opus_ci_password'
CI_CONFIG_BRAND = 'MySQL'


@pytest.fixture
def unset_test_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove the ``OPUS_TEST_DB_*`` variables from the environment.

    Whoever is running the suite may have any of them exported, and a test of what
    happens when none is set has to hold whatever the developer's shell says.

    Parameters:
        monkeypatch: The patcher, which restores the environment afterwards.
    """
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.usefixtures('unset_test_variables')
def test_environment_names_the_server(
    monkeypatch: pytest.MonkeyPatch, ci_config_path: Path
) -> None:
    """The variables set is what CI does, and they win over the configuration file."""
    monkeypatch.setenv(OPUS_CONFIG_ENV_VAR, str(ci_config_path))
    monkeypatch.setenv(HOST_ENV_VAR, '127.0.0.1')
    monkeypatch.setenv(USER_ENV_VAR, 'root')
    monkeypatch.setenv(PASSWORD_ENV_VAR, 'opus_import_tests')

    credentials = resolve_credentials()

    assert credentials.host == '127.0.0.1'
    assert credentials.user == 'root'
    assert credentials.password == 'opus_import_tests'
    assert credentials.brand == DEFAULT_BRAND
    assert credentials.database == ''


@pytest.mark.usefixtures('unset_test_variables')
def test_environment_names_a_postgresql_server(
    monkeypatch: pytest.MonkeyPatch, ci_config_path: Path
) -> None:
    """The brand and the database a PostgreSQL connection opens come from the set too."""
    monkeypatch.setenv(OPUS_CONFIG_ENV_VAR, str(ci_config_path))
    monkeypatch.setenv(BRAND_ENV_VAR, 'PostgreSQL')
    monkeypatch.setenv(DATABASE_ENV_VAR, 'opus_tests')

    credentials = resolve_credentials()

    assert credentials.brand == 'PostgreSQL'
    assert credentials.database == 'opus_tests'
    assert credentials.host == DEFAULT_HOST


@pytest.mark.usefixtures('unset_test_variables')
@pytest.mark.parametrize(
    ('written', 'brand'),
    [('postgresql', 'PostgreSQL'), ('POSTGRESQL', 'PostgreSQL'), ('mysql', 'MySQL')],
)
def test_the_environments_brand_is_read_in_any_case(
    monkeypatch: pytest.MonkeyPatch, written: str, brand: str
) -> None:
    """The brand is given in one spelling, as the configuration file's is, so a test that
    looks something up by brand finds it whatever case the variable was written in."""
    monkeypatch.setenv(BRAND_ENV_VAR, written)

    assert resolve_credentials().brand == brand


@pytest.mark.usefixtures('unset_test_variables')
def test_a_brand_the_environment_names_that_is_none_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown brand stops the run, naming the variable and the brands it may name,
    rather than running on a default nobody asked for."""
    monkeypatch.setenv(BRAND_ENV_VAR, 'Postgres')

    with pytest.raises(ConfigError, match=f'{BRAND_ENV_VAR} must be one of MySQL, PostgreSQL'):
        resolve_credentials()


@pytest.mark.usefixtures('unset_test_variables')
@pytest.mark.parametrize('name', [HOST_ENV_VAR, USER_ENV_VAR, PASSWORD_ENV_VAR])
def test_one_variable_makes_the_environment_the_only_source(
    monkeypatch: pytest.MonkeyPatch, ci_config_path: Path, name: str
) -> None:
    """The three are read as a set, so one of them set means the file is not read.

    Reading them one at a time would pair the file's user with the environment's
    password on a machine that has both, which is a login failure whose cause is in
    neither place.
    """
    monkeypatch.setenv(OPUS_CONFIG_ENV_VAR, str(ci_config_path))
    monkeypatch.setenv(name, 'from-the-environment')

    credentials = resolve_credentials()

    assert credentials.host == ('from-the-environment' if name == HOST_ENV_VAR else DEFAULT_HOST)
    assert credentials.user == ('from-the-environment' if name == USER_ENV_VAR else DEFAULT_USER)
    assert credentials.password == ('from-the-environment' if name == PASSWORD_ENV_VAR else '')


@pytest.mark.usefixtures('unset_test_variables')
def test_configuration_file_supplies_the_server(
    monkeypatch: pytest.MonkeyPatch, ci_config_path: Path
) -> None:
    """With no variable set, the server comes out of ``OPUS_CONFIG``."""
    monkeypatch.setenv(OPUS_CONFIG_ENV_VAR, str(ci_config_path))

    credentials = resolve_credentials()

    assert credentials.host == CI_CONFIG_HOST
    assert credentials.user == CI_CONFIG_USER
    assert credentials.password == CI_CONFIG_PASSWORD
    assert credentials.brand == CI_CONFIG_BRAND
    assert credentials.database == ''


@pytest.mark.usefixtures('unset_test_variables')
def test_neither_source_falls_back_to_a_local_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """With nothing set at all, the suite tries a passwordless root on the loopback address.

    A run of the suite always has ``OPUS_CONFIG``, because pytest-django reads it at
    collection; the golden generator is what can be run without it.
    """
    monkeypatch.delenv(OPUS_CONFIG_ENV_VAR, raising=False)

    credentials = resolve_credentials()

    assert credentials.host == DEFAULT_HOST
    assert credentials.user == DEFAULT_USER
    assert credentials.password == ''
    assert credentials.brand == DEFAULT_BRAND


@pytest.mark.usefixtures('unset_test_variables')
def test_an_unreadable_configuration_file_is_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A file that cannot be read stops the run rather than falling back.

    The variable is what the run was pointed at. Falling back would run the suite against
    a server nobody named, which on a developer's machine is a server holding real data.
    """
    monkeypatch.setenv(OPUS_CONFIG_ENV_VAR, str(tmp_path / 'absent.toml'))

    with pytest.raises(ConfigError, match='Cannot read the OPUS configuration file'):
        resolve_credentials()


@pytest.mark.usefixtures('unset_test_variables')
def test_the_golden_generator_records_on_the_brand_and_database_the_suite_resolves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generator's run and its cleanup go to the resolved brand and database, with
    the server named on its command line in place of the resolved one."""
    monkeypatch.setenv(BRAND_ENV_VAR, 'PostgreSQL')
    monkeypatch.setenv(DATABASE_ENV_VAR, 'opus_tests')
    given: list[DatabaseCredentials] = []

    class StopError(Exception):
        """Ends the generator where its run would start importing."""

    def perform_run(root: Path, schema: str, credentials: DatabaseCredentials, **_: Any) -> None:
        given.append(credentials)
        raise StopError

    def drop_schema(credentials: DatabaseCredentials, schema: str) -> None:
        given.append(credentials)

    monkeypatch.setattr(build_run, 'perform_run', perform_run)
    monkeypatch.setattr(build_run, 'drop_schema', drop_schema)

    with pytest.raises(StopError):
        make_mini_goldens.main(['--host', 'elsewhere', '--user', 'me', '--password', 'pw'])

    expected = DatabaseCredentials(
        'elsewhere', 'me', 'pw', brand='PostgreSQL', database='opus_tests'
    )
    assert given == [expected, expected]
