"""Tests for the dump and the load on PostgreSQL, which copy one schema to a second server.

``database/dump_db.sh`` and ``database/load_db.sh`` run from a copy of the chain whose
``deploy.env`` reader is a stand-in setting the database variables with the brand
PostgreSQL, with a fake ``pg_dump``, ``pg_restore`` and ``psql`` first on ``PATH`` that
record their arguments, the password file they were given, and what they read. The fake
``pg_restore`` prints a restore script of the form PostgreSQL's own writes for one schema
(``_RESTORE_SCRIPT``), so these tests pin what reaches ``psql``. The filter that renames
the schema is awk, and is run under each awk the machine has.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess  # nosec B404
from typing import TYPE_CHECKING

import pytest

from opus_deploy import scripts

from .conftest import BASH, defines_only_functions, write_recorder

if TYPE_CHECKING:
    from pathlib import Path

#: The schema the stand-in archive holds: an import's name, which pg_dump quotes for its
#: upper-case letter.
_SOURCE = 'opus3_20261219T120000_1'

#: The schema a load creates on the peer.
_TARGET = 'opus3_20261219T130000_2'

#: A restore script of the form pg_restore writes for an archive of one schema: the
#: schema quoted, its collation, a view, a cast to an enum type, the text of setval's
#: regclass, and rows of a COPY that hold the schema's name and a COMMIT as data.
_RESTORE_SCRIPT = f"""--
-- PostgreSQL database dump
--

\\restrict K3y
SET statement_timeout = 0;
SELECT pg_catalog.set_config('search_path', '', false);
CREATE SCHEMA "{_SOURCE}";
CREATE COLLATION "{_SOURCE}".case_accent_insensitive (provider = icu, deterministic = false, locale = 'und-u-ks-level1');
CREATE TYPE "{_SOURCE}".mult__display AS ENUM (
    'Y',
    'N'
);
CREATE TABLE "{_SOURCE}".mult (
    label character varying(50) NOT NULL COLLATE "{_SOURCE}".case_accent_insensitive,
    display "{_SOURCE}".mult__display DEFAULT 'Y'::"{_SOURCE}".mult__display NOT NULL
);
CREATE VIEW "{_SOURCE}".obs_general WITH (security_invoker='true') AS
 SELECT label FROM "{_SOURCE}".mult;
COPY "{_SOURCE}".mult (label, display) FROM stdin;
"{_SOURCE}".mult	Y
COMMIT;	N
\\.
SELECT pg_catalog.setval('"{_SOURCE}".mult_id_seq', 1, false);

\\unrestrict K3y
--
-- PostgreSQL database dump complete
--

"""

#: What the filter makes of `_RESTORE_SCRIPT` for a load under `_TARGET`: the schema
#: renamed everywhere it is one, inside a transaction, and the rows as they were.
_RENAMED = (
    'BEGIN;\n'
    + _RESTORE_SCRIPT.replace(f'"{_SOURCE}".mult\tY', '\0')
    .replace(f'"{_SOURCE}"', f'"{_TARGET}"')
    .replace('\0', f'"{_SOURCE}".mult\tY')
    + 'COMMIT;\n'
)

#: The awks the filter is run under: whichever of them this machine has.
_AWKS = [name for name in ('gawk', 'mawk') if shutil.which(name)]


def _run_database_script(
    tmp_path: Path,
    script: str,
    *arguments: str,
    settings: dict[str, str] | None = None,
    restore_script: str = _RESTORE_SCRIPT,
    archive_schemas: tuple[str, ...] = (_SOURCE,),
    peer_has: bool = False,
    load_status: int = 0,
    awk: str | None = None,
) -> tuple[int, str, str]:
    """Run one of the database scripts with a stand-in deploy.env and faked clients.

    Parameters:
        tmp_path: A scratch directory. Its ``dumps`` directory is OPUS_DB_DUMP_DIR, and
            its ``tmp`` directory is TMPDIR.
        script: ``dump_db.sh`` or ``load_db.sh``.
        arguments: The script's arguments.
        settings: Variables of the stand-in ``deploy.env`` in place of the defaults.
        restore_script: What the fake ``pg_restore --file=-`` prints.
        archive_schemas: The schemas the fake ``pg_restore --list`` lists.
        peer_has: Whether the fake ``psql`` finds the target schema on the peer.
        load_status: What the fake ``psql`` exits with when given the restore script.
        awk: The awk first on ``PATH``, or None for the machine's own.

    Returns:
        The script's status, everything it printed, and the record of each client call:
        a line of the client's name and arguments, followed for ``pg_dump`` by the
        password file's mode and contents and the value of ``PGPASSWORD``, and for
        ``psql`` by what it read on its standard input.
    """
    chain = tmp_path / 'chain'
    scripts.write_scripts(chain)
    values = {
        'OPUS_DB_BRAND': 'PostgreSQL',
        'OPUS_DB_DATABASE': 'opus',
        'OPUS_DB_DUMP_DIR': str(tmp_path / 'dumps'),
        'OPUS_DB_HOST': 'db.local',
        'OPUS_PEER_DB_HOST': 'peer.local',
        'OPUS_DB_USER': 'opus',
        'OPUS_DB_PASSWORD': 'se:cr\\et',
        **(settings or {}),
    }
    (chain / 'import_and_deploy' / '_read_deploy_env.sh').write_text(
        ''.join(f'{name}={shlex.quote(value)}\n' for name, value in values.items()),
        encoding='utf-8',
    )
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    (tmp_path / 'tmp').mkdir()
    calls = tmp_path / 'calls'
    recorded = shlex.quote(str(calls))
    script_file = tmp_path / 'restore.sql'
    script_file.write_text(restore_script, encoding='utf-8')
    write_recorder(
        fake_bin / 'pg_dump',
        calls,
        f'echo "password file mode $(stat -c %a "$PGPASSFILE"): $(cat "$PGPASSFILE")" >> {recorded}\n'
        f'echo "PGPASSWORD ${{PGPASSWORD-unset}}" >> {recorded}\n'
        'for argument; do\n'
        '    if [[ $argument == --file=* ]]; then echo archive > "${argument#--file=}"; fi\n'
        'done',
    )
    listing = ''.join(
        f'{index}; 2615 {16384 + index} SCHEMA - {schema} opus\\n'
        for index, schema in enumerate(archive_schemas, start=3)
    )
    write_recorder(
        fake_bin / 'pg_restore',
        calls,
        f'if [[ $1 == --list ]]; then printf {shlex.quote(listing)}; exit 0; fi\n'
        f'cat {shlex.quote(str(script_file))}',
    )
    write_recorder(
        fake_bin / 'psql',
        calls,
        f'input=$(cat)\necho "$input" >> {recorded}\n'
        f'if [[ $input == *pg_namespace* ]]; then echo {int(peer_has)}; fi\n'
        f'if [[ $input == BEGIN* ]]; then exit {load_status}; fi',
    )
    path = f'{fake_bin}:/usr/bin:/bin'
    if awk is not None:
        awk_bin = tmp_path / 'awk_bin'
        awk_bin.mkdir()
        (awk_bin / 'awk').symlink_to(shutil.which(awk) or awk)
        path = f'{awk_bin}:{path}'
    assert BASH is not None
    finished = subprocess.run(  # nosec B603 - bash and the packaged script
        [BASH, str(chain / 'database' / script), *arguments],
        env={'PATH': path, 'TMPDIR': str(tmp_path / 'tmp'), 'PGPASSWORD': 'from-the-shell'},
        capture_output=True,
        text=True,
        check=False,
    )
    ran = calls.read_text(encoding='utf-8') if calls.exists() else ''
    return finished.returncode, finished.stdout + finished.stderr, ran


def _write_dump(tmp_path: Path, name: str = _SOURCE) -> None:
    """Put an archive where the load looks for one: the fake pg_restore reads none."""
    dumps = tmp_path / 'dumps'
    dumps.mkdir(exist_ok=True)
    (dumps / f'{name}.dump').write_text('archive\n', encoding='utf-8')


def _connection(host: str) -> str:
    """The connection arguments every client is given, for one host."""
    return f'--host={host} --username=opus --dbname=opus --no-password'


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(
    ('arguments', 'written'),
    [((_SOURCE,), _SOURCE), ((_SOURCE, _TARGET), _TARGET)],
    ids=['dump-name', 'named'],
)
def test_the_dump_is_pg_dumps_archive_of_the_one_schema(
    tmp_path: Path, arguments: tuple[str, ...], written: str
) -> None:
    """The schema is named as a pattern that matches it alone, letter case and all, and
    the archive is written as ``<dump name>.dump`` in the dump directory."""
    status, output, ran = _run_database_script(tmp_path, 'dump_db.sh', *arguments)
    assert status == 0, output
    assert ran.splitlines()[0] == (
        f'pg_dump {_connection("db.local")} --schema="{_SOURCE}" --format=custom '
        f'--file={tmp_path}/dumps/{written}.dump'
    )
    assert (tmp_path / 'dumps' / f'{written}.dump').read_text(encoding='utf-8') == 'archive\n'


@pytest.mark.skipif(BASH is None, reason='needs bash')
def test_the_password_reaches_the_client_in_a_file_only_its_owner_reads(
    tmp_path: Path,
) -> None:
    """Never on a command line; in libpq's password file, mode 600, with a colon and a
    backslash escaped as libpq reads them; a PGPASSWORD from the shell, which libpq
    would read first, is not passed on; and the file is gone when the script ends."""
    status, output, ran = _run_database_script(tmp_path, 'dump_db.sh', _SOURCE)
    assert status == 0, output
    first, password_file, pgpassword = ran.splitlines()[:3]
    assert 'se:cr' not in first
    assert password_file == 'password file mode 600: *:*:*:opus:se\\:cr\\\\et'
    assert pgpassword == 'PGPASSWORD unset'
    assert list((tmp_path / 'tmp').iterdir()) == []


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('awk', _AWKS)
def test_the_load_creates_the_target_schema_in_one_transaction(tmp_path: Path, awk: str) -> None:
    """The peer is asked for the target first; the script psql reads names the target
    wherever it named the source as a schema, keeps the rows as they were, and commits
    once, at its end; then every table of the target is analyzed."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(tmp_path, 'load_db.sh', _SOURCE, _TARGET, awk=awk)
    assert status == 0, output
    archive = f'{tmp_path}/dumps/{_SOURCE}.dump'
    psql = f'psql {_connection("peer.local")} --no-psqlrc'
    calls = ran.split('\n')
    assert calls[0] == (
        f'{psql} --tuples-only --no-align --set=ON_ERROR_STOP=1 --set=schema={_TARGET}'
    )
    assert 'pg_namespace' in calls[1]
    assert f'pg_restore --list {archive}' in calls
    assert f'pg_restore --file=- --no-owner --no-privileges --no-tablespaces {archive}' in calls
    load = calls.index(f'{psql} --quiet --set=ON_ERROR_STOP=1 --output=/dev/null')
    assert '\n'.join(calls[load + 1 :]).startswith(_RENAMED)
    assert ran.rstrip('\n').endswith(
        f'{psql} --quiet --set=ON_ERROR_STOP=1 --set=schema={_TARGET} --output=/dev/null\n'
        'SET statement_timeout = 0;\n'
        "               SELECT format('ANALYZE %I.%I', schemaname, tablename) FROM pg_tables\n"
        "               WHERE schemaname = :'schema' ORDER BY tablename \\gexec"
    )
    assert f'Loading {_TARGET} into opus on peer.local' in output


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('awk', _AWKS)
def test_a_bare_source_name_is_renamed(tmp_path: Path, awk: str) -> None:
    """CREATE SCHEMA, a qualified name, a cast and setval's text, all unquoted; and not
    where the name is the tail of a longer one."""
    script = (
        'CREATE SCHEMA served;\n'
        "CREATE TABLE served.mult (display served.mult__display DEFAULT 'Y'::served.mult__display);\n"
        'CREATE TABLE served.other (kind xserved.kind);\n'
        "SELECT pg_catalog.setval('served.mult_id_seq', 1, false);\n"
        '-- PostgreSQL database dump complete\n'
    )
    _write_dump(tmp_path, 'served')
    status, output, ran = _run_database_script(
        tmp_path,
        'load_db.sh',
        'served',
        _TARGET,
        restore_script=script,
        archive_schemas=('served',),
        awk=awk,
    )
    assert status == 0, output
    target = f'"{_TARGET}"'
    assert (
        'BEGIN;\n'
        f'CREATE SCHEMA {target};\n'
        f"CREATE TABLE {target}.mult (display {target}.mult__display DEFAULT 'Y'::{target}.mult__display);\n"
        f'CREATE TABLE {target}.other (kind xserved.kind);\n'
        f"SELECT pg_catalog.setval('{target}.mult_id_seq', 1, false);\n"
        '-- PostgreSQL database dump complete\n'
        'COMMIT;\n'
    ) in ran


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('awk', _AWKS)
@pytest.mark.parametrize(
    ('script', 'why'),
    [
        (
            _RESTORE_SCRIPT.replace(
                'SET statement_timeout = 0;', f'COMMENT ON SCHEMA "{_SOURCE}" IS \'served\';'
            ),
            f'names {_SOURCE} where it cannot be renamed',
        ),
        (
            _RESTORE_SCRIPT.replace('SET statement_timeout = 0;', 'COMMIT;'),
            'holds a transaction statement of its own',
        ),
        (
            _RESTORE_SCRIPT.split(f'COPY "{_SOURCE}"')[0],
            'ended before pg_restore finished it',
        ),
    ],
    ids=['unrenamable-name', 'transaction-statement', 'cut-short'],
)
def test_a_script_the_filter_cannot_vouch_for_reaches_psql_without_a_commit(
    tmp_path: Path, awk: str, script: str, why: str
) -> None:
    """psql rolls back what it was given when its input ends with no COMMIT, and the
    load fails however psql exits."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(
        tmp_path, 'load_db.sh', _SOURCE, _TARGET, restore_script=script, awk=awk
    )
    assert status == 1
    assert why in output
    assert 'COMMIT;\n' not in ran.split('--output=/dev/null\n', 1)[1].replace('COMMIT;\tN', '')
    assert f'the load of {_TARGET} failed, and was rolled back' in output
    assert 'ANALYZE' not in ran


@pytest.mark.skipif(BASH is None, reason='needs bash')
def test_a_load_psql_refuses_is_reported_and_not_analyzed(tmp_path: Path) -> None:
    """ON_ERROR_STOP ends psql at the first error, which rolls the transaction back."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(
        tmp_path, 'load_db.sh', _SOURCE, _TARGET, load_status=3
    )
    assert status == 1
    assert f'the load of {_TARGET} failed, and was rolled back' in output
    assert 'ANALYZE' not in ran


@pytest.mark.skipif(BASH is None, reason='needs bash')
def test_the_load_refuses_a_schema_the_peer_has(tmp_path: Path) -> None:
    """It loads nothing over a schema that may be served, and says how to replace one:
    the workers stopped, the schema dropped, the cache emptied, and the sessions and
    carts lost."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(
        tmp_path, 'load_db.sh', _SOURCE, _TARGET, peer_has=True
    )
    assert status == 1
    assert f'opus on peer.local already has the schema {_TARGET}' in output
    assert f'load_db.sh {_SOURCE} <another name>' in output
    assert 'stop every worker that serves it' in output
    assert 'DROP SCHEMA ... CASCADE' in output
    assert 'restarting memcached' in output
    assert 'sessions and carts' in output
    assert 'pg_restore' not in ran


@pytest.mark.skipif(BASH is None, reason='needs bash')
def test_the_load_refuses_a_dump_that_is_not_there(tmp_path: Path) -> None:
    """It names the archive it looked for and asks the peer nothing."""
    status, output, ran = _run_database_script(tmp_path, 'load_db.sh', 'opus3_x', 'opus3_y')
    assert status == 1
    assert f'{tmp_path}/dumps/opus3_x.dump does not exist. Run dump_db.sh opus3_x first.' in (
        output
    )
    assert ran == ''


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('name', ['o' * 64, 'é' * 32], ids=['64-letters', '64-bytes'])
def test_the_load_refuses_a_name_postgresql_would_cut_short(tmp_path: Path, name: str) -> None:
    """A schema name is at most 63 bytes, however many characters they are."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(tmp_path, 'load_db.sh', _SOURCE, name)
    assert status == 1
    assert 'a name is 1 to 63 bytes' in output
    assert ran == ''


@pytest.mark.skipif(BASH is None, reason='needs bash')
def test_the_load_refuses_an_archive_of_more_than_one_schema(tmp_path: Path) -> None:
    """The archive names the schema renamed, so it has to name exactly one."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(
        tmp_path, 'load_db.sh', _SOURCE, _TARGET, archive_schemas=(_SOURCE, 'other')
    )
    assert status == 1
    assert 'holds 2 schemas, not one' in output
    assert '--no-owner' not in ran


def test_the_postgresql_helper_defines_only_functions(tmp_path: Path) -> None:
    """The scripts source it, so sourcing it runs nothing."""
    scripts.write_scripts(tmp_path)
    assert defines_only_functions(tmp_path / 'database' / '_postgresql.sh')
