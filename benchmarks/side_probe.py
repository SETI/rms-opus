"""Questions the harness asks a side's own code, run by that side's interpreter.

A side is one of the two versions of OPUS an A/B compares -- the before side, the commit
a change starts from, or the after side, the commit with the change -- as a checkout of
that commit and a virtual environment with the checkout installed (`benchmarks.sides`).

The harness always runs from the PR's checkout, but what a side imports, which settings
it starts with, and which bundles an import descriptor stands for are properties of
that side's code. So the harness runs this file as a script with the side's interpreter
in isolated mode (``python -I benchmarks/side_probe.py ...``), which keeps this
directory off ``sys.path``: everything imported below comes from the side's own
installation. For the same reason it imports nothing from `benchmarks` and only names
that exist on every commit from the harness's first on, apart from the one it looks for
and falls back from (`_descriptor_resolver`).

Subcommands, each printing one JSON value on standard output:

``expand GROUPS``
    ``GROUPS`` is a JSON list of bundle descriptors, one string per import invocation.
    Prints, for each, the bundles that invocation imports: its descriptors expanded the
    way the import expands them, less every bundle the import deliberately skips (its
    bundle-registry entry has no instrument class). Reads ``OPUS_CONFIG`` for the
    holdings.

``settings``
    Prints the cache backend and location, ``CACHE_MIDDLEWARE_SECONDS``, and the
    transaction isolation level of a database connection, as the side's settings
    produce them under ``OPUS_CONFIG``, on whichever brand it names.

``database``
    Prints which server the side's web application connects to under ``OPUS_CONFIG``:
    the connection's vendor and the database name its settings give it, and on
    PostgreSQL the database the server reports, the schema unqualified names resolve
    in (``current_schema()``) and the server's identity (`SERVER_IDENTITY_QUERY`), each
    null on any other vendor. A side whose application cannot reach the server the
    configuration names fails here, as it would serving.

``origins PACKAGE...``
    Prints, for each named top-level package, the directory the interpreter finds it
    in, or null where it finds no such package. Finds them without importing them, so
    it needs no configuration.
"""

import argparse
import importlib
import json
import os
import sys
from types import ModuleType

#: What identifies a PostgreSQL server to any role that can connect to it: the system
#: identifier ``initdb`` gave its cluster and the time its postmaster started, in seconds
#: since the epoch, both as text. PostgreSQL grants both functions to every role.
SERVER_IDENTITY_QUERY = (
    'SELECT (SELECT system_identifier FROM pg_control_system())::text, '
    'extract(epoch FROM pg_postmaster_start_time())::text'
)


def _descriptor_resolver() -> ModuleType:
    """Return the side's module holding ``yield_import_bundle_ids``.

    It is ``opus_import.bundle_descriptors`` where the side has that module, and
    ``opus_import.import_util`` on a side from before it, which held the resolver.
    """
    try:
        return importlib.import_module('opus_import.bundle_descriptors')
    except ModuleNotFoundError:
        return importlib.import_module('opus_import.import_util')


def _import_arguments(group: str) -> argparse.Namespace:
    """Return the arguments of an ``opus_import --import`` naming one group's descriptors.

    Only what a side's resolver reads is set; a side reads no more than it knows.

    Parameters:
        group: One invocation's comma-separated descriptors.
    """
    return argparse.Namespace(
        bundles=[group],
        exclude_bundles=None,
        log_suppress_traceback=False,
        do_import=True,
        join=False,
    )


def _expand(groups_json: str) -> list[list[str]]:
    """Expand each group of descriptors into the bundles its invocation imports.

    Parameters:
        groups_json: A JSON list of strings, each one invocation's comma-separated
            descriptors.

    Returns:
        One list of bundle ids per group, in import order.
    """
    import pdslogger
    from pdsfile import Pds3File, Pds4File

    from opus_config import get_config
    from opus_import.context import ImportContext
    from opus_import.steps import do_import_tables

    config = get_config()
    # The same shelf rules opus_import.cli applies, so a descriptor resolves here
    # exactly as it does in the import.
    Pds3File.use_shelves_only()
    Pds4File.use_shelves_only()
    Pds3File.require_shelves(True)
    Pds3File.preload(config.paths.pds3_holdings)
    Pds4File.preload(config.paths.pds4_holdings)

    resolver = _descriptor_resolver()
    logger = pdslogger.PdsLogger('benchmarks.side_probe')
    expanded = []
    for group in json.loads(groups_json):
        ctx = ImportContext(args=_import_arguments(group), logger=logger)
        imported = []
        for bundle_id in resolver.yield_import_bundle_ids(ctx):
            vol_info = do_import_tables.lookup_vol_info(bundle_id)
            if vol_info is not None and vol_info['instrument_class'] is not None:
                imported.append(bundle_id)
        expanded.append(imported)
    return expanded


def _settings() -> dict[str, object]:
    """Report the cache and database settings the side's web application starts with.

    Returns:
        The cache backend class path, its location (None for a backend without one),
        ``CACHE_MIDDLEWARE_SECONDS``, and the isolation level a connection reports.
    """
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'opus_app.settings')
    import django
    from django.conf import settings
    from django.db import connection

    django.setup()
    cache = settings.CACHES['default']
    with connection.cursor() as cursor:
        if connection.vendor == 'postgresql':
            cursor.execute('SHOW transaction_isolation')
        else:
            cursor.execute('SELECT @@SESSION.transaction_isolation')
        isolation = cursor.fetchone()[0]
    return {
        'cache_backend': cache['BACKEND'],
        'cache_location': cache.get('LOCATION'),
        'cache_middleware_seconds': settings.CACHE_MIDDLEWARE_SECONDS,
        'isolation_level': isolation,
    }


def _database() -> dict[str, object]:
    """Report which server, database and schema the side's web application connects to.

    Returns:
        ``vendor`` and ``name`` (the database name in the connection's settings), and
        ``database``, ``schema`` and ``server`` (the two texts of `SERVER_IDENTITY_QUERY`)
        as a PostgreSQL server reports them, each None on any other vendor.
    """
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'opus_app.settings')
    import django
    from django.db import connection

    django.setup()
    database = schema = server = None
    with connection.cursor() as cursor:
        if connection.vendor == 'postgresql':
            cursor.execute('SELECT current_database(), current_schema()')
            database, schema = cursor.fetchone()
            cursor.execute(SERVER_IDENTITY_QUERY)
            server = list(cursor.fetchone())
    return {
        'vendor': connection.vendor,
        'name': str(connection.settings_dict['NAME']),
        'database': database,
        'schema': schema,
        'server': server,
    }


def _origins(packages: list[str]) -> dict[str, str | None]:
    """Report the directory the interpreter finds each package in, without importing it.

    Parameters:
        packages: Top-level package names.

    Returns:
        Each name, mapped to the directory of its ``__init__.py``, or to None where the
        interpreter finds no such package or one without that file.
    """
    import importlib.util

    origins: dict[str, str | None] = {}
    for name in packages:
        spec = importlib.util.find_spec(name)
        origin = None if spec is None else spec.origin
        origins[name] = None if origin is None else os.path.dirname(origin)
    return origins


def main() -> None:
    """Answer the one question named on the command line."""
    parser = argparse.ArgumentParser(prog='side_probe')
    commands = parser.add_subparsers(dest='command', required=True)
    expand = commands.add_parser('expand')
    expand.add_argument('groups')
    commands.add_parser('settings')
    commands.add_parser('database')
    origins = commands.add_parser('origins')
    origins.add_argument('packages', nargs='+')
    args = parser.parse_args()
    answer: object
    if args.command == 'expand':
        answer = _expand(args.groups)
    elif args.command == 'origins':
        answer = _origins(args.packages)
    elif args.command == 'database':
        answer = _database()
    else:
        answer = _settings()
    sys.stdout.write(json.dumps(answer) + '\n')


if __name__ == '__main__':
    main()
