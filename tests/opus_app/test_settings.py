"""Tests for the Django settings the OPUS configuration file supplies.

Nothing in the web application reads the configuration itself: `opus_app.settings`
reads it once and publishes each value under the name the application already uses, so
a value wired to the wrong name would reach production as a working site pointed at the
wrong directory or URL. The configuration below therefore gives every key a distinct
value, and the test asserts where each one comes out.

The settings module is imported in a subprocess, because what is being checked is what
one OPUS process reads at startup.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from opus_config import OPUS_CONFIG_ENV_VAR

#: A configuration whose every value is distinct, so that a setting read from the wrong
#: key cannot pass by holding a plausible value.
DISTINCT_CONFIG = """\
[database]
brand = "MySQL"
host = "database-host"
database = "database-database"
schema = "database-schema"
user = "database-user"
password = "database-password"

[paths]
pds3_holdings = "/paths/pds3-holdings"
pds4_holdings = "/paths/pds4-holdings"
opus_log_file = "/paths/opus-log-file.txt"
import_log_dir = "/paths/import-log-dir"
tar_dir = "/paths/tar-dir/"
manifest_dir = "/paths/manifest-dir/"
last_blog_update_file = "/paths/last-blog-update-file.txt"
notification_file = "/paths/notification-file.html"
static_root = "/paths/static-root"
opus_static_root = "/paths/opus-static-root"

[django]
secret_key = "django-secret-key"
debug = true
allowed_hosts = ["django-allowed-host-1", "django-allowed-host-2"]
cache_server_prefix = "django-cache-server-prefix"
cache_location = "127.0.0.1:2"
conn_max_age = 45
conn_health_checks = false
public_url = "https://django-public-url.example.org/"
product_http_path = "https://django-product-http-path.example.org/"
viewmaster_url = "https://django-viewmaster-url.example.org/"
tar_file_url = "https://django-tar-file-url.example.org/"
log_file_level = "ERROR"
log_console_level = "CRITICAL"
log_django_level = "DEBUG"
log_api_calls = "INFO"
fake_api_delays = -125
fake_error404_probability = 0.25
fake_error500_probability = 0.75

[import]
log_file = "/import/log-file.log"
debug_log_file = "/import/debug-log-file.log"
"""

#: Every setting the configuration file supplies, and the value `DISTINCT_CONFIG` gives
#: it. This is the mapping `opus_app.settings` implements, written out.
EXPECTED_SETTINGS = {
    'SECRET_KEY': 'django-secret-key',
    'DEBUG': True,
    'ALLOWED_HOSTS': ['django-allowed-host-1', 'django-allowed-host-2'],
    'STATIC_ROOT': '/paths/static-root',
    'DB_HOST_NAME': 'database-host',
    'DB_SCHEMA_NAME': 'database-schema',
    'DB_USER': 'database-user',
    'DB_PASSWORD': 'database-password',
    'PDS3_DATA_DIR': '/paths/pds3-holdings',
    'PDS4_DATA_DIR': '/paths/pds4-holdings',
    'OPUS_STATIC_ROOT': '/paths/opus-static-root',
    'CACHE_SERVER_PREFIX': 'django-cache-server-prefix',
    'CACHE_LOCATION': '127.0.0.1:2',
    'PUBLIC_OPUS_URL': 'https://django-public-url.example.org/',
    'PRODUCT_HTTP_PATH': 'https://django-product-http-path.example.org/',
    'VIEWMASTER_ROOT_PATH': 'https://django-viewmaster-url.example.org/',
    'TAR_FILE_PATH': '/paths/tar-dir/',
    'MANIFEST_FILE_PATH': '/paths/manifest-dir/',
    'TAR_FILE_URL_PATH': 'https://django-tar-file-url.example.org/',
    'OPUS_LAST_BLOG_UPDATE_FILE': '/paths/last-blog-update-file.txt',
    'OPUS_NOTIFICATION_FILE': '/paths/notification-file.html',
    'OPUS_LOG_FILE': '/paths/opus-log-file.txt',
    'OPUS_LOG_FILE_LEVEL': 'ERROR',
    'OPUS_LOG_CONSOLE_LEVEL': 'CRITICAL',
    'OPUS_LOG_DJANGO_LEVEL': 'DEBUG',
    'OPUS_LOG_API_CALLS': 'INFO',
    'OPUS_FAKE_API_DELAYS': -125,
    'OPUS_FAKE_SERVER_ERROR404_PROBABILITY': 0.25,
    'OPUS_FAKE_SERVER_ERROR500_PROBABILITY': 0.75,
}

_DUMP_SETTINGS = (
    'import json, sys; import opus_app.settings as settings; '
    'print(json.dumps({name: getattr(settings, name) '
    'for name in sys.argv[1:]}))'
)


def _import_settings(
    config: Path | None, directory: Path, *names: str
) -> subprocess.CompletedProcess[str]:
    """Import the settings module in a subprocess and print the settings asked for.

    Parameters:
        config: The configuration file to name in the environment, or None to run with
            no configuration at all.
        directory: Working directory for the subprocess, which no setting depends on.
        names: The settings to print, as one JSON object.

    Returns:
        The finished process, its standard output holding the JSON object when the
        import succeeded.
    """
    env = dict(os.environ)
    if config is None:
        env.pop(OPUS_CONFIG_ENV_VAR, None)
    else:
        env[OPUS_CONFIG_ENV_VAR] = str(config)
    return subprocess.run(
        [sys.executable, '-c', _DUMP_SETTINGS, *names],
        capture_output=True,
        text=True,
        cwd=directory,
        env=env,
        check=False,
    )


@pytest.fixture
def distinct_config(tmp_path: Path) -> Path:
    """Write `DISTINCT_CONFIG` to a throwaway file.

    Returns:
        The path of the written configuration file.
    """
    path = tmp_path / 'opus.toml'
    path.write_text(DISTINCT_CONFIG)
    return path


@pytest.fixture
def loaded_settings(distinct_config: Path, tmp_path: Path) -> dict[str, object]:
    """Import the settings module against `DISTINCT_CONFIG` once for every test.

    Returns:
        Every setting of `EXPECTED_SETTINGS`, as the settings module publishes it.
    """
    result = _import_settings(distinct_config, tmp_path, *EXPECTED_SETTINGS)
    assert result.returncode == 0, result.stderr
    loaded: dict[str, object] = json.loads(result.stdout)
    return loaded


@pytest.mark.parametrize('name', list(EXPECTED_SETTINGS))
def test_settings_publish_the_configured_value(
    loaded_settings: dict[str, object], name: str
) -> None:
    """Each setting holds the value its own configuration key supplies."""
    assert loaded_settings[name] == EXPECTED_SETTINGS[name]


def test_allowed_hosts_is_a_list(loaded_settings: dict[str, object]) -> None:
    """Django documents ALLOWED_HOSTS as a list, whatever the file's array becomes."""
    assert isinstance(loaded_settings['ALLOWED_HOSTS'], list)


@pytest.mark.parametrize(
    ('brand', 'engine'),
    [
        ('MySQL', 'django.db.backends.mysql'),
        ('PostgreSQL', 'django.db.backends.postgresql'),
    ],
)
def test_database_engine_follows_the_configured_brand(
    tmp_path: Path, brand: str, engine: str
) -> None:
    """The engine is selected from the brand the import pipeline reads from too.

    Were it hardcoded, a configuration naming one brand would drive the import pipeline
    and the web application at two different databases without saying so.
    """
    path = tmp_path / 'opus.toml'
    path.write_text(DISTINCT_CONFIG.replace('brand = "MySQL"', f'brand = "{brand}"'))
    result = _import_settings(path, tmp_path, 'DATABASES')
    assert result.returncode == 0, result.stderr
    databases: dict[str, dict[str, str]] = json.loads(result.stdout)['DATABASES']
    assert databases['default']['ENGINE'] == engine


def _database_settings(tmp_path: Path, brand: str) -> dict[str, Any]:
    """Return ``DATABASES['default']`` as the settings publish it for a brand."""
    path = tmp_path / 'opus.toml'
    path.write_text(DISTINCT_CONFIG.replace('brand = "MySQL"', f'brand = "{brand}"'))
    result = _import_settings(path, tmp_path, 'DATABASES')
    assert result.returncode == 0, result.stderr
    default: dict[str, Any] = json.loads(result.stdout)['DATABASES']['default']
    return default


def test_mysql_connects_to_the_schema(tmp_path: Path) -> None:
    """MySQL's database is the schema; the configuration's database key is not read."""
    default = _database_settings(tmp_path, 'MySQL')
    assert default['NAME'] == 'database-schema'
    assert default['TEST'] == {'NAME': 'database-schema'}
    assert 'OPTIONS' not in default


def test_postgresql_connects_to_the_database_and_searches_the_schema(tmp_path: Path) -> None:
    """PostgreSQL connects to the database and finds the tables in the schema.

    The test database is the served one, as on MySQL, so nothing names a database a
    test run could create or destroy.
    """
    default = _database_settings(tmp_path, 'PostgreSQL')
    assert default['NAME'] == 'database-database'
    assert default['OPTIONS'] == {'options': '-c search_path="database-schema"'}
    assert default['TEST'] == {'NAME': 'database-database'}


def _settings_for(tmp_path: Path, brand: str, *names: str, **database: str) -> dict[str, Any]:
    """Return settings as published for a brand, with ``[database]`` keys given new values.

    Parameters:
        tmp_path: The test's directory.
        brand: The configured brand.
        names: The settings to return.
        database: Each ``[database]`` key to change, and its value, written as a TOML
            string in a file of UTF-8.

    Returns:
        The settings, by name.
    """
    text = DISTINCT_CONFIG.replace('brand = "MySQL"', f'brand = "{brand}"')
    for key, value in database.items():
        # TOML takes a JSON string's escapes but for a surrogate pair, so a character
        # outside ASCII is written as itself.
        text = text.replace(
            f'{key} = "database-{key}"', f'{key} = {json.dumps(value, ensure_ascii=False)}'
        )
    path = tmp_path / 'opus.toml'
    path.write_text(text, encoding='utf-8')
    result = _import_settings(path, tmp_path, *names)
    assert result.returncode == 0, result.stderr
    loaded: dict[str, Any] = json.loads(result.stdout)
    return loaded


@pytest.mark.parametrize(
    ('schema', 'option'),
    [
        ('MixedCase', '-c search_path="MixedCase"'),
        ('two words', '-c search_path="two\\ words"'),
        ('a"quote', '-c search_path="a""quote"'),
        ('back\\slash', '-c search_path="back\\\\slash"'),
        ('tab\tline\nfeed', '-c search_path="tab\\\tline\\\nfeed"'),
        ('comma,dot.', '-c search_path="comma,dot."'),
        ('\U00010400\u00e9', '-c search_path="\U00010400\u00e9"'),
    ],
    ids=[
        'case',
        'space',
        'double-quote',
        'backslash',
        'tab-and-newline',
        'punctuation',
        'outside-the-bmp',
    ],
)
def test_postgresql_search_path_is_quoted_and_escaped(
    tmp_path: Path, schema: str, option: str
) -> None:
    """The schema is one quoted identifier, escaped for libpq's ``options`` string.

    The server splits ``options`` at unescaped white space and reads a backslash as an
    escape; the identifier doubles an embedded double quote and keeps the name's case.
    """
    loaded = _settings_for(tmp_path, 'PostgreSQL', 'DATABASES', schema=schema)
    assert loaded['DATABASES']['default']['OPTIONS'] == {'options': option}


@pytest.mark.parametrize(
    ('brand', 'database', 'schema', 'prefix'),
    [
        ('MySQL', 'database-database', 'database-schema', 'opus:database-schema'),
        ('MySQL', 'database-database', 'opus_small', 'opus:opus_small'),
        (
            'PostgreSQL',
            'database-database',
            'database-schema',
            'opus:644b4a854a0c93b983225649300594eae60c5258010e725e5f012f86d61ea2f7',
        ),
        (
            'PostgreSQL',
            'a:b',
            'c',
            'opus:2a8b547246743af1b169b6fa0b59a3d694bb8fff270aff83a1bf107987db97e3',
        ),
        (
            'PostgreSQL',
            'a',
            'b:c',
            'opus:69788377bb87063c71e1d8202e2fa3bb2b93c07e934f1648d7645a32e63503f6',
        ),
    ],
    ids=[
        'mysql-schema',
        'mysql-schema-with-underscore',
        'postgresql-database-and-schema',
        'postgresql-colon-in-the-database',
        'postgresql-colon-in-the-schema',
    ],
)
def test_cache_key_prefix_names_the_data(
    tmp_path: Path, brand: str, database: str, schema: str, prefix: str
) -> None:
    """MySQL's schema is its database; PostgreSQL's prefix is a digest of both names.

    Two PostgreSQL databases on one server may each hold a schema of the same name, so
    the schema alone would let two installations read each other's cached values. The
    digest is of the JSON list of the two names, so a ':' in either cannot make two
    pairs' prefixes the same.
    """
    loaded = _settings_for(tmp_path, brand, 'CACHE_KEY_PREFIX', database=database, schema=schema)
    assert loaded['CACHE_KEY_PREFIX'] == prefix


#: The longest prefix memcached could be handed on PostgreSQL: ``opus:`` and 64
#: hexadecimal digits, as long as ``opus:`` and the longest MySQL schema name.
_POSTGRESQL_PREFIX_PATTERN = r'opus:[0-9a-f]{64}'


@pytest.mark.parametrize(
    ('database', 'schema'),
    [
        ('database-database', 'two words'),
        ('database-database', 'c:d\te'),
        ('\u00e9' * 31, '\u00e9' * 31),
        ('d' * 63, '\U00010400' * 15),
        ('line\nfeed', 'nul\u0000name'),
    ],
    ids=['space', 'colon-and-tab', 'longest-accented', 'longest-non-bmp', 'control-characters'],
)
def test_postgresql_cache_key_prefix_is_a_fixed_length_key(
    tmp_path: Path, database: str, schema: str
) -> None:
    """Whatever names the loader accepts, the prefix is 69 characters memcached takes in a key.

    Memcached refuses white space and control characters in a key and a key longer than
    250 bytes; percent-encoding a name the loader accepts, of 63 bytes, could triple it.
    """
    loaded = _settings_for(
        tmp_path, 'PostgreSQL', 'CACHE_KEY_PREFIX', database=database, schema=schema
    )
    assert re.fullmatch(_POSTGRESQL_PREFIX_PATTERN, loaded['CACHE_KEY_PREFIX'])


def test_settings_omit_static_root_when_the_file_does(tmp_path: Path) -> None:
    """A configuration without static_root leaves Django's own default in place.

    A development or test installation never runs collectstatic, so it has nothing to
    point the setting at.
    """
    path = tmp_path / 'opus.toml'
    path.write_text(DISTINCT_CONFIG.replace('static_root = "/paths/static-root"\n', ''))
    result = _import_settings(path, tmp_path, 'STATIC_ROOT')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'STATIC_ROOT': None}


#: A stand-in for the ``pymemcache`` package: a client that records the address it was
#: built with and accepts every write, so the settings take their memcached branch
#: without a memcached running.
_STUB_PYMEMCACHE = {
    'pymemcache/__init__.py': 'from pymemcache import client, exceptions\n',
    'pymemcache/exceptions.py': 'class MemcacheError(Exception):\n    pass\n',
    'pymemcache/client/__init__.py': 'from pymemcache.client import base\n',
    'pymemcache/client/base.py': (
        'class Client:\n'
        '    def __init__(self, server, **options):\n'
        '        self.server = server\n'
        '        self.options = options\n'
        '    def set(self, key, value, noreply=None):\n'
        '        self.noreply = noreply\n'
        '        return True\n'
        '    def close(self):\n'
        '        pass\n'
    ),
}

_DUMP_CACHE = (
    'import json; import opus_app.settings as settings; '
    'print(json.dumps({"caches": settings.CACHES, '
    '"probed": settings._memcache_client.server, '
    '"noreply": settings._memcache_client.noreply}))'
)


def _dump_cache_with_stub(distinct_config: Path, tmp_path: Path) -> dict[str, Any]:
    """Import the settings with the stub ``pymemcache`` and return `_DUMP_CACHE`'s output."""
    stub_root = tmp_path / 'stub'
    for relative, text in _STUB_PYMEMCACHE.items():
        path = stub_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    env = dict(os.environ)
    env[OPUS_CONFIG_ENV_VAR] = str(distinct_config)
    env['PYTHONPATH'] = os.pathsep.join([str(stub_root), env.get('PYTHONPATH', '')])
    result = subprocess.run(
        [sys.executable, '-c', _DUMP_CACHE],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    dumped: dict[str, Any] = json.loads(result.stdout)
    return dumped


def test_cache_location_reaches_the_probe_and_caches(distinct_config: Path, tmp_path: Path) -> None:
    """The configured memcached is the one probed and the one Django's cache uses.

    A stub client stands in for ``pymemcache``, so the memcached branch is taken
    whether or not the real package or a memcached is present.
    """
    dumped = _dump_cache_with_stub(distinct_config, tmp_path)
    assert dumped['probed'] == ['127.0.0.1', 2]
    assert dumped['caches']['default']['LOCATION'] == '127.0.0.1:2'


def test_the_probe_waits_for_memcached_to_answer(distinct_config: Path, tmp_path: Path) -> None:
    """The probe's write asks for a reply, so a server that never answers is not used.

    pymemcache's clients default to not reading one, which proves only that the
    connection took the bytes.
    """
    assert _dump_cache_with_stub(distinct_config, tmp_path)['noreply'] is False


def test_a_socket_location_reaches_the_probe_and_caches(tmp_path: Path) -> None:
    """A memcached on a Unix socket is probed at the socket's path.

    pymemcache's client takes the bare path, and Django's backend the ``unix:`` form,
    which it hands to pymemcache's own parser.
    """
    path = tmp_path / 'opus.toml'
    path.write_text(
        DISTINCT_CONFIG.replace(
            'cache_location = "127.0.0.1:2"',
            'cache_location = "unix:/run/memcached/memcached.socket"',
        )
    )
    dumped = _dump_cache_with_stub(path, tmp_path)
    assert dumped['probed'] == '/run/memcached/memcached.socket'
    assert dumped['caches']['default']['LOCATION'] == 'unix:/run/memcached/memcached.socket'


def test_a_failed_memcached_is_a_cache_miss_not_an_error(
    distinct_config: Path, tmp_path: Path
) -> None:
    """The cache is told to swallow a failed memcached, and to give up on it quickly."""
    options = _dump_cache_with_stub(distinct_config, tmp_path)['caches']['default']['OPTIONS']
    assert options['ignore_exc'] is True
    assert 0 < options['connect_timeout'] <= 1
    assert 0 < options['timeout'] <= 1


def test_the_connection_lifetime_reaches_the_database_settings(
    distinct_config: Path, tmp_path: Path
) -> None:
    """The configured lifetime and health check are what Django's connection uses."""
    result = _import_settings(distinct_config, tmp_path, 'DATABASES')
    assert result.returncode == 0, result.stderr
    default = json.loads(result.stdout)['DATABASES']['default']
    assert default['CONN_MAX_AGE'] == 45
    assert default['CONN_HEALTH_CHECKS'] is False


def test_settings_require_the_configuration_variable(tmp_path: Path) -> None:
    """Without OPUS_CONFIG the site refuses to start, naming the variable to set."""
    result = _import_settings(None, tmp_path, 'SECRET_KEY')
    assert result.returncode != 0
    assert OPUS_CONFIG_ENV_VAR in result.stderr
    assert 'ConfigError' in result.stderr


def test_settings_report_an_invalid_configuration(tmp_path: Path) -> None:
    """An invalid configuration stops the site with the file and the key named."""
    path = tmp_path / 'opus.toml'
    path.write_text(DISTINCT_CONFIG.replace('secret_key = "django-secret-key"\n', ''))
    result = _import_settings(path, tmp_path, 'SECRET_KEY')
    assert result.returncode != 0
    assert "[django] is missing the required key 'secret_key'" in result.stderr
