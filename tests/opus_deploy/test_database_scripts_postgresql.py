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
    listed_script: str | None = None,
    archive_schemas: tuple[str, ...] = (_SOURCE,),
    archive_owner: str = 'opus',
    peer_has: bool = False,
    dump_status: int = 0,
    load_status: int = 0,
    analyze_status: int = 0,
    awk: str | None = None,
    dumped_from: str = '16.16 (Ubuntu 16.16-0ubuntu0.24.04.1)',
    client_version: str = 'pg_restore (PostgreSQL) 16.16 (Ubuntu 16.16-0ubuntu0.24.04.1)',
    peer_version: str = '160016',
) -> tuple[int, str, str]:
    """Run one of the database scripts with a stand-in deploy.env and faked clients.

    Parameters:
        tmp_path: A scratch directory. Its ``dumps`` directory is OPUS_DB_DUMP_DIR, and
            its ``tmp`` directory is TMPDIR.
        script: ``dump_db.sh`` or ``load_db.sh``.
        arguments: The script's arguments.
        settings: Variables of the stand-in ``deploy.env`` in place of the defaults.
        restore_script: What the fake ``pg_restore --file=-`` prints.
        listed_script: What the fake ``pg_restore --use-list=...`` prints, or None for
            `restore_script`.
        archive_schemas: The schemas the fake ``pg_restore --list`` lists.
        archive_owner: The owner the fake ``pg_restore --list`` gives each schema.
        peer_has: Whether the fake ``psql`` finds the target schema on the peer.
        dump_status: What the fake ``pg_dump`` exits with.
        load_status: What the fake ``psql`` exits with when given the restore script.
        analyze_status: What the fake ``psql`` exits with when asked to analyze.
        awk: The awk first on ``PATH``, or None for the machine's own.
        dumped_from: The version the fake ``pg_restore --list`` says the archive was
            dumped from.
        client_version: What the fake ``pg_restore --version`` prints.
        peer_version: What the fake ``psql`` prints for ``server_version_num``.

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
        'done\n'
        f'exit {dump_status}',
    )
    listing = f';\\n;     Dumped from database version: {dumped_from}\\n;\\n' + ''.join(
        f'{index}; 2615 {16384 + index} SCHEMA - {schema} {archive_owner}\\n'
        for index, schema in enumerate(archive_schemas, start=3)
    )
    listed_file = tmp_path / 'listed.sql'
    listed_file.write_text(
        restore_script if listed_script is None else listed_script, encoding='utf-8'
    )
    write_recorder(
        fake_bin / 'pg_restore',
        calls,
        f'if [[ $1 == --list ]]; then printf {shlex.quote(listing)}; exit 0; fi\n'
        f'if [[ $1 == --version ]]; then echo {shlex.quote(client_version)}; exit 0; fi\n'
        'if [[ $1 == --use-list=* ]]; then\n'
        f'    echo "listed $(cat "${{1#--use-list=}}")" >> {recorded}\n'
        f'    cat {shlex.quote(str(listed_file))}\n'
        '    exit 0\n'
        'fi\n'
        f'cat {shlex.quote(str(script_file))}',
    )
    write_recorder(
        fake_bin / 'psql',
        calls,
        f'input=$(cat)\necho "$input" >> {recorded}\n'
        f'if [[ $input == *pg_namespace* ]]; then echo {int(peer_has)}; fi\n'
        f'if [[ $input == *server_version_num* ]]; then echo {shlex.quote(peer_version)}; fi\n'
        f'if [[ $input == BEGIN* ]]; then exit {load_status}; fi\n'
        f'if [[ $input == *ANALYZE* ]]; then exit {analyze_status}; fi',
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
    return f"--host={host} --username=opus --dbname=dbname='opus' --no-password"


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
    assert f'{psql} --quiet --set=ON_ERROR_STOP=1 --output=/dev/null' in calls
    # pg_restore and psql start together, so either may record its call first; psql
    # records what it read in one piece once its input ends.
    assert f'\n{_RENAMED}' in ran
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


#: Scripts of a bare-named source whose literals and bodies the filter reads through and
#: leaves as they are: each written with ``{schema}`` for the schema's name.
_READ_THROUGH = {
    'multi-line-literal': (
        'CREATE SCHEMA {schema};\n'
        "CREATE TABLE {schema}.t (a text DEFAULT 'COPY x FROM stdin;'::text);\n"
        "COMMENT ON TABLE {schema}.t IS 'one\n"
        'COPY x FROM stdin;\n'
        '-- PostgreSQL database dump complete\n'
        "BEGIN;';\n"
        "CREATE TABLE {schema}.u (a integer DEFAULT nextval('{schema}.u_seq'::regclass));\n"
        '-- PostgreSQL database dump complete\n'
    ),
    'dollar-quoted-body': (
        'CREATE SCHEMA {schema};\n'
        'CREATE FUNCTION {schema}.touch() RETURNS trigger\n'
        '    LANGUAGE plpgsql\n'
        '    AS $body$\n'
        'BEGIN\n'
        "    -- the table's rows\n"
        "    RAISE NOTICE 'COPY x FROM stdin;';\n"
        '    RETURN NEW;\n'
        'END\n'
        '$body$;\n'
        'CREATE TABLE {schema}.t (a integer);\n'
        '-- PostgreSQL database dump complete\n'
    ),
    'escaped-literal': (
        'CREATE SCHEMA {schema};\n'
        "CREATE TABLE {schema}.t (a text DEFAULT E'it\\'s\n"
        'COPY x FROM stdin;\n'
        "'::text);\n"
        'CREATE TABLE {schema}.u (a integer);\n'
        '-- PostgreSQL database dump complete\n'
    ),
}


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('awk', _AWKS)
@pytest.mark.parametrize('case', sorted(_READ_THROUGH))
def test_literals_and_bodies_are_read_through_and_left_as_they_are(
    tmp_path: Path, awk: str, case: str
) -> None:
    """A literal or a body over several lines is read to its end: a line in it that looks
    like a COPY, a transaction statement or the closing comment is text, and the
    statements after it are renamed. Only the regclass text of nextval is renamed inside
    a literal."""
    _write_dump(tmp_path, 'served')
    status, output, ran = _run_database_script(
        tmp_path,
        'load_db.sh',
        'served',
        _TARGET,
        restore_script=_READ_THROUGH[case].format(schema='served'),
        archive_schemas=('served',),
        awk=awk,
    )
    assert status == 0, output
    renamed = _READ_THROUGH[case].format(schema=f'"{_TARGET}"')
    assert f'BEGIN;\n{renamed}COMMIT;\n' in ran


#: Scripts the filter refuses: the source schema each is loaded from, the script, the
#: reason the filter gives, and text psql is never given, the source renamed where the
#: filter leaves it as it is: inside a literal, a body or the rows of a COPY that does
#: not start its line.
_REFUSED = {
    'default-naming-the-source': (
        'served',
        "CREATE SCHEMA served;\nCREATE TABLE served.t (a text DEFAULT 'served.x'::text);\n",
        'names served inside a literal',
        f'\'"{_TARGET}".x\'',
    ),
    'comment-naming-the-quoted-source': (
        _SOURCE,
        f'CREATE SCHEMA "{_SOURCE}";\n'
        f'CREATE TABLE "{_SOURCE}".t (a text);\n'
        f'COMMENT ON TABLE "{_SOURCE}".t IS \'see\n"{_SOURCE}".u\';\n',
        f'names {_SOURCE} inside a literal',
        f'"{_TARGET}".u',
    ),
    'body-naming-the-source': (
        'served',
        'CREATE SCHEMA served;\n'
        'CREATE FUNCTION served.f() RETURNS integer LANGUAGE sql AS $$\n'
        'SELECT count(*) FROM served.t\n'
        '$$;\n',
        'names served inside a dollar-quoted body',
        f'FROM "{_TARGET}".t',
    ),
    'copy-after-another-statement': (
        'served',
        'CREATE SCHEMA served;\nSET x = 1; COPY served.t (a) FROM stdin;\nserved.x\n\\.\n',
        'holds a COPY not alone on its line',
        f'"{_TARGET}".x\n',
    ),
}


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('awk', _AWKS)
@pytest.mark.parametrize('case', sorted(_REFUSED))
def test_a_literal_or_body_naming_the_source_is_refused_not_renamed(
    tmp_path: Path, awk: str, case: str
) -> None:
    """The load fails with no COMMIT, and psql is never given the literal, the body or
    the rows with the source renamed."""
    source, script, why, never = _REFUSED[case]
    _write_dump(tmp_path, source)
    status, output, ran = _run_database_script(
        tmp_path,
        'load_db.sh',
        source,
        _TARGET,
        restore_script=f'{script}-- PostgreSQL database dump complete\n',
        archive_schemas=(source,),
        awk=awk,
    )
    given = ran.split('--output=/dev/null\n', 1)[1]
    assert status == 1
    assert why in output
    assert 'COMMIT;' not in given
    assert never not in given


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('awk', _AWKS)
@pytest.mark.parametrize('source', ['cart', 'mult'])
def test_a_schema_named_as_one_of_its_tables_loads_under_its_own_name_alone(
    tmp_path: Path, awk: str, source: str
) -> None:
    """The table's name is the schema's, which the filter cannot tell from the schema
    where nothing qualifies it: under another name the load is refused, saying so and
    naming the load that works; under its own name nothing is renamed and it loads."""
    script = (
        f'CREATE SCHEMA {source};\n'
        f'CREATE TABLE {source}.{source} (id integer);\n'
        '-- PostgreSQL database dump complete\n'
    )
    loads = {}
    for target in (_TARGET, source):
        (tmp_path / target).mkdir()
        _write_dump(tmp_path / target, source)
        loads[target] = _run_database_script(
            tmp_path / target,
            'load_db.sh',
            source,
            target,
            restore_script=script,
            archive_schemas=(source,),
            awk=awk,
        )

    status, output, ran = loads[_TARGET]
    assert status == 1
    assert f'names {source} where it cannot be renamed' in output
    assert f'an object of its own named {source}' in output
    assert f'under its own name, {source}' in output
    assert 'COMMIT;' not in ran.split('--output=/dev/null\n', 1)[1]
    status, output, ran = loads[source]
    assert status == 0, output
    created = script.replace(f'CREATE SCHEMA {source};', f'CREATE SCHEMA "{source}";')
    assert f'BEGIN;\n{created}COMMIT;\n' in ran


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
@pytest.mark.parametrize(
    ('dumped_from', 'client', 'peer', 'refusal'),
    [
        (
            '19.0',
            'pg_restore (PostgreSQL) 19.0',
            '160016',
            'was dumped from PostgreSQL 19, and peer.local runs\nPostgreSQL 16.',
        ),
        (
            '16.16 (Ubuntu 16.16-0ubuntu0.24.04.1)',
            'pg_restore (PostgreSQL) 19.0',
            '160016',
            "pg_restore is PostgreSQL 19's, and peer.local runs PostgreSQL 16.",
        ),
    ],
    ids=['peer-older-than-the-dump', 'pg-restore-later-than-the-peer'],
)
def test_the_load_refuses_versions_that_cannot_load_before_loading_anything(
    tmp_path: Path, dumped_from: str, client: str, peer: str, refusal: str
) -> None:
    """A peer older than the dump's server, or than pg_restore, is refused plainly."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(
        tmp_path,
        'load_db.sh',
        _SOURCE,
        _TARGET,
        dumped_from=dumped_from,
        client_version=client,
        peer_version=peer,
    )
    assert status == 1
    assert refusal in output
    assert 'BEGIN;' not in ran
    assert '--file=-' not in ran


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(
    ('dumped_from', 'client', 'peer'),
    [
        ('16.16 (Ubuntu 16.16-0ubuntu0.24.04.1)', 'pg_restore (PostgreSQL) 16.16', '160016'),
        ('16.16', 'pg_restore (PostgreSQL) 19.0', '190000'),
        ('16.16', 'pg_restore (PostgreSQL) 17.2', '190000'),
    ],
    ids=['all-one-version', 'later-peer-and-its-clients', 'clients-between'],
)
def test_the_load_goes_ahead_when_the_versions_fit(
    tmp_path: Path, dumped_from: str, client: str, peer: str
) -> None:
    """A peer of the dump's major version or later, with a pg_restore no later, loads."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(
        tmp_path,
        'load_db.sh',
        _SOURCE,
        _TARGET,
        dumped_from=dumped_from,
        client_version=client,
        peer_version=peer,
    )
    assert status == 0, output
    assert 'BEGIN;' in ran


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(
    ('dumped_from', 'client', 'peer', 'message'),
    [
        ('', 'pg_restore (PostgreSQL) 16.16', '160016', 'does not say which PostgreSQL'),
        ('16.16', 'pg_restore', '160016', 'pg_restore does not say'),
        ('16.16', 'pg_restore (PostgreSQL) 16.16', 'ERROR', 'could not ask peer.local which'),
    ],
    ids=['archive', 'client', 'peer'],
)
def test_the_load_refuses_when_a_version_cannot_be_read(
    tmp_path: Path, dumped_from: str, client: str, peer: str, message: str
) -> None:
    """A version that cannot be read stops the load before anything is loaded."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(
        tmp_path,
        'load_db.sh',
        _SOURCE,
        _TARGET,
        dumped_from=dumped_from,
        client_version=client,
        peer_version=peer,
    )
    assert status == 1
    assert message in output
    assert 'BEGIN;' not in ran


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
@pytest.mark.parametrize(
    'name',
    ['o' * 64, 'é' * 32, 'é', 'opus-copy', 'opus copy', '$user', 'opus"copy'],
    ids=['64-letters', '64-bytes', 'non-ascii', 'hyphen', 'space', 'dollar', 'quote'],
)
def test_the_load_refuses_a_name_the_import_cannot_open_before_loading(
    tmp_path: Path, name: str
) -> None:
    """The import names a schema only by ASCII letters, digits and underscores, at most
    63 of them, the bytes PostgreSQL keeps of a name; the load asks the peer nothing for
    another name."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(tmp_path, 'load_db.sh', _SOURCE, name)
    assert status == 1
    assert (
        f"'{name}' cannot name an OPUS schema: a name is 1 to 63 ASCII letters, digits"
        ' and underscores.'
    ) in ' '.join(output.split())
    assert ran == ''


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('name', ['o' * 63, 'Opus_3', '1'], ids=['63-letters', 'mixed', 'digit'])
def test_the_load_accepts_every_name_the_import_can_open(tmp_path: Path, name: str) -> None:
    """Upper-case letters and a leading digit are names the import quotes."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(tmp_path, 'load_db.sh', _SOURCE, name)
    assert status == 0, output
    assert f'CREATE SCHEMA "{name}";' in ran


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


#: A restore script of a bare-named source, ``served``, with one table.
_SERVED_SCRIPT = (
    'CREATE SCHEMA served;\n'
    'CREATE TABLE served.t (a integer);\n'
    '-- PostgreSQL database dump complete\n'
)


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('awk', _AWKS)
@pytest.mark.parametrize('owner', ['opus', 'opus owner'], ids=['owner', 'owner-with-a-space'])
def test_the_source_is_read_from_the_archive_whatever_its_owner_is_called(
    tmp_path: Path, awk: str, owner: str
) -> None:
    """pg_restore --list writes the schema's name and its owner's apart by a space alone,
    so the name is read from the CREATE SCHEMA the archive's one schema entry restores
    to, and the schema is renamed whatever the owner's name holds."""
    _write_dump(tmp_path, 'served')
    status, output, ran = _run_database_script(
        tmp_path,
        'load_db.sh',
        'served',
        _TARGET,
        restore_script=_SERVED_SCRIPT,
        archive_schemas=('served',),
        archive_owner=owner,
        awk=awk,
    )
    assert status == 0, output
    assert (
        f'BEGIN;\nCREATE SCHEMA "{_TARGET}";\nCREATE TABLE "{_TARGET}".t (a integer);\n'
        '-- PostgreSQL database dump complete\nCOMMIT;\n'
    ) in ran
    assert f'pg_restore --use-list=/dev/stdin --file=- {tmp_path}/dumps/served.dump' in ran
    assert '\nlisted 3;\n' in ran


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(
    ('listed', 'name'),
    [
        ('CREATE SCHEMA "Opus ""3""";\n', 'Opus "3"'),
        ('SET x = 1;\nCREATE SCHEMA "001";\n', '001'),
        ('CREATE SCHEMA served;\n', 'served'),
    ],
    ids=['quoted', 'digits', 'bare'],
)
def test_the_source_is_read_unquoted_from_its_create_schema(
    tmp_path: Path, listed: str, name: str
) -> None:
    """pg_restore quotes a name as an identifier, doubling a quote in it."""
    _write_dump(tmp_path)
    chain = tmp_path / 'chain'
    status, output, _ran = _run_database_script(
        tmp_path, 'dump_db.sh', _SOURCE, listed_script=listed
    )
    assert status == 0, output
    assert BASH is not None
    finished = subprocess.run(  # nosec B603 - bash and the packaged helper
        [
            BASH,
            '-c',
            f'source {shlex.quote(str(chain / "database" / "_postgresql.sh"))}; '
            f'dumped_postgresql_schema {shlex.quote(str(tmp_path / "dumps" / _SOURCE))}.dump',
        ],
        env={'PATH': f'{tmp_path}/bin:/usr/bin:/bin'},
        capture_output=True,
        text=True,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    assert finished.stdout == f'{name}\n'


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(
    'listed',
    ['SET x = 1;\n', 'CREATE SCHEMA a;\nCREATE SCHEMA b;\n', 'CREATE SCHEMA "a\n";\n'],
    ids=['none', 'two', 'over-two-lines'],
)
def test_an_archive_whose_schema_cannot_be_read_is_refused(tmp_path: Path, listed: str) -> None:
    """The load names the one schema it renames, or loads nothing."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(
        tmp_path, 'load_db.sh', _SOURCE, _TARGET, listed_script=listed
    )
    assert status == 1
    assert 'does not say which schema it holds' in output
    assert '--no-owner' not in ran


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('awk', _AWKS)
def test_a_script_creating_no_schema_of_the_source_reaches_psql_without_a_commit(
    tmp_path: Path, awk: str
) -> None:
    """Whatever names the source, the load commits only once the filter has created the
    target in place of the source's CREATE SCHEMA: here the source read is not the
    schema the script creates, so nothing is renamed and nothing committed."""
    _write_dump(tmp_path, 'served')
    status, output, ran = _run_database_script(
        tmp_path,
        'load_db.sh',
        'served',
        _TARGET,
        restore_script=_SERVED_SCRIPT,
        listed_script='CREATE SCHEMA other;\n',
        archive_schemas=('other',),
        awk=awk,
    )
    given = ran.split('--output=/dev/null\n', 1)[1]
    assert status == 1
    assert 'the restore script creates no schema other' in output
    assert 'COMMIT;' not in given
    assert f'the load of {_TARGET} failed, and was rolled back' in output
    assert 'ANALYZE' not in ran


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('awk', _AWKS)
@pytest.mark.parametrize(
    ('source', 'target'),
    [('001', '1'), ('1', '1.0'), ('10', '1e1')],
    ids=['leading-zero', 'decimal', 'exponent'],
)
def test_names_that_read_as_the_same_number_are_different_schemas(
    tmp_path: Path, awk: str, source: str, target: str
) -> None:
    """The filter compares the two names as text, never as numbers, so it renames."""
    script = (
        f'CREATE SCHEMA "{source}";\n'
        f'CREATE TABLE "{source}".t (a integer);\n'
        '-- PostgreSQL database dump complete\n'
    )
    chain = tmp_path / 'chain'
    scripts.write_scripts(chain)
    awk_bin = tmp_path / 'awk_bin'
    awk_bin.mkdir()
    (awk_bin / 'awk').symlink_to(shutil.which(awk) or awk)
    assert BASH is not None
    finished = subprocess.run(  # nosec B603 - bash and the packaged helper
        [
            BASH,
            '-c',
            f'source {shlex.quote(str(chain / "database" / "_postgresql.sh"))}; '
            f'rename_schema_in_restore_script {shlex.quote(source)} {shlex.quote(target)}',
        ],
        input=script,
        env={'PATH': f'{awk_bin}:/usr/bin:/bin'},
        capture_output=True,
        text=True,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    assert finished.stdout == 'BEGIN;\n' + script.replace(f'"{source}"', f'"{target}"') + (
        'COMMIT;\n'
    )


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(
    'database',
    ['opus=archive', "it's \\ a db", 'postgresql://other@elsewhere/opus', 'postgres://x'],
    ids=['equals', 'quote-and-backslash', 'uri', 'short-uri'],
)
def test_every_client_reads_the_database_name_as_a_name(tmp_path: Path, database: str) -> None:
    """A name holding ``=`` or starting as a URI would be read by the client programs as
    a connection string; each is given it as the value of a quoted ``dbname``, with a
    quote and a backslash in it escaped as libpq reads them."""
    quoted = "dbname='" + database.replace('\\', '\\\\').replace("'", "\\'") + "'"
    settings = {'OPUS_DB_DATABASE': database}
    (tmp_path / 'dump').mkdir()
    (tmp_path / 'load').mkdir()
    status, output, dumped = _run_database_script(
        tmp_path / 'dump', 'dump_db.sh', _SOURCE, settings=settings
    )
    assert status == 0, output
    load = tmp_path / 'load'
    _write_dump(load)
    status, output, loaded = _run_database_script(
        load, 'load_db.sh', _SOURCE, _TARGET, settings=settings
    )
    assert status == 0, output
    ran = dumped + loaded
    clients = [line for line in ran.splitlines() if line.startswith(('pg_dump ', 'psql '))]
    assert len(clients) == 5
    assert all(f' --dbname={quoted} --no-password' in line for line in clients)
    assert ran.count('--dbname=') == 5


@pytest.mark.skipif(BASH is None, reason='needs bash')
def test_a_dump_pg_dump_fails_fails(tmp_path: Path) -> None:
    """pg_dump's status ends the script, which says nothing of success."""
    status, output, _ran = _run_database_script(tmp_path, 'dump_db.sh', _SOURCE, dump_status=3)
    assert status == 3
    assert 'Dumping schema' in output


@pytest.mark.skipif(BASH is None, reason='needs bash')
def test_a_load_whose_statistics_fail_fails_and_says_the_schema_is_loaded(
    tmp_path: Path,
) -> None:
    """The schema is committed before its tables are analyzed, so the failure says it is
    there and what is left to do."""
    _write_dump(tmp_path)
    status, output, ran = _run_database_script(
        tmp_path, 'load_db.sh', _SOURCE, _TARGET, analyze_status=3
    )
    assert status == 1
    assert f'{_TARGET} is loaded, and PostgreSQL could not gather its statistics.' in output
    assert 'ANALYZE each of its tables' in output
    assert 'rolled back' not in output
    assert f'\n{_RENAMED}' in ran
