"""How the copy proves a load finished, records a verification, and hands a copy to a run."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
import pytest

from benchmarks.bench_server import SERVER_TOML
from benchmarks.brand_copy import CopyError, VerifiedCopy, _cli, read_verified_copy
from benchmarks.brand_copy._definition import (
    Column,
    ForeignKey,
    Key,
    KeyPart,
    SchemaDefinition,
    Table,
    View,
)
from benchmarks.brand_copy._dump import rows_file
from benchmarks.brand_copy._pg_types import TextCollation, collation_definition
from benchmarks.brand_copy._postgres import check_collation, check_new_collation, create_collation
from benchmarks.brand_copy._record import (
    completion_problems,
    completion_record,
    dump_fingerprint,
    file_digest,
    forget_verifications,
    read_completion,
    verification_path,
    write_verification,
)
from benchmarks.brand_copy._verify import collation_problems, postgres_structure_problems
from benchmarks.pg_dialect import TextProfile

if TYPE_CHECKING:
    from collections.abc import Iterator

_ID = Column('id', 'int unsigned', 'int', nullable=False)
_OPUS_ID = Column(
    'opus_id',
    'varchar(40)',
    'varchar',
    nullable=False,
    charset='ascii',
    collation='ascii_general_ci',
    length=40,
)
_TABLE = Table(
    name='obs_child',
    columns=(_ID, _OPUS_ID),
    primary_key=('opus_id',),
    keys=(Key('opus_id', True, (KeyPart('opus_id'),)),),
    foreign_keys=(ForeignKey('fk', ('id',), 'parent', ('id',), 'CASCADE', 'RESTRICT'),),
    auto_increment=None,
    create_statement='',
    rows=1,
)
_DEFINITION = SchemaDefinition(
    's',
    'utf8mb4',
    'utf8mb4_0900_ai_ci',
    '8.4',
    (_TABLE,),
    (View('v', (), 'select `opus_id` AS `opus_id` from `obs_child`', True, '', ('obs_child',)),),
)
_PROFILE = TextProfile.from_json(
    json.dumps(
        {
            'schema': 's',
            'tables': {
                'obs_child': {
                    'id': {'order': 'not_text', 'nullable': False},
                    'opus_id': {'order': 'upper', 'nullable': False},
                }
            },
        }
    )
)


def _dump_dir(tmp_path: Path) -> Path:
    """Write a dump directory of `_DEFINITION` with its one row file and a text profile."""
    (tmp_path / 'definition.json').write_text(_DEFINITION.to_json(), encoding='utf-8')
    path = rows_file(tmp_path, _TABLE.name)
    path.parent.mkdir()
    path.write_text('1\tCOISS_1\n', encoding='utf-8')
    (tmp_path / 'text_profile.json').write_text('{}\n', encoding='utf-8')
    return tmp_path


def _verified(directory: Path, **changes: Any) -> dict[str, Any]:
    """Return a verification record of the dump as it stands, with changes."""
    profile = directory / 'text_profile.json'
    record = {
        'source_schema': 's',
        'reload_schema': 's_reload',
        'database': 'opus_probe',
        'text_collation': 'C',
        'dump': dump_fingerprint(directory, _DEFINITION),
        'profile_path': str(profile),
        'profile': file_digest(profile),
        'data_directory': '/pg/data',
        'loads': {'reload': {'dump': 'r'}, 'postgresql': {'dump': 'p'}},
        'mismatches': [],
    }
    record.update(changes)
    return record


# The dump's fingerprint.


def test_rewriting_a_row_file_changes_the_fingerprint(tmp_path: Path) -> None:
    """A row file's size and modification time are part of it."""
    directory = _dump_dir(tmp_path)
    before = dump_fingerprint(directory, _DEFINITION)
    path = rows_file(directory, _TABLE.name)
    status = path.stat()
    os.utime(path, ns=(status.st_atime_ns, status.st_mtime_ns + 1))
    assert dump_fingerprint(directory, _DEFINITION) != before


def test_changing_the_definition_changes_the_fingerprint(tmp_path: Path) -> None:
    """The definition is read byte for byte."""
    directory = _dump_dir(tmp_path)
    before = dump_fingerprint(directory, _DEFINITION)
    (directory / 'definition.json').write_text(_DEFINITION.to_json() + ' ', encoding='utf-8')
    assert dump_fingerprint(directory, _DEFINITION) != before


def test_a_missing_row_file_is_an_incomplete_dump(tmp_path: Path) -> None:
    """Without its rows the dump has no state to name."""
    directory = _dump_dir(tmp_path)
    rows_file(directory, _TABLE.name).unlink()
    with pytest.raises(CopyError, match=r'obs_child\.tsv is missing'):
        dump_fingerprint(directory, _DEFINITION)


# Completion records.


def test_a_completion_record_reads_back() -> None:
    """The record is JSON with the dump's fingerprint and the facts given."""
    record = read_completion(completion_record('abc', text_collation='C'))
    assert record is not None
    assert (record['dump'], record['text_collation']) == ('abc', 'C')


@pytest.mark.parametrize('text', [None, '', 'a comment', '[1]', '{"dump": 1}'])
def test_anything_else_is_no_completion_record(text: str | None) -> None:
    """A schema comment someone else wrote is not a record."""
    assert read_completion(text) is None


@pytest.mark.parametrize(
    ('record', 'expected'),
    [
        (None, ['reload: no completion record, so its load did not run to its end']),
        ({'dump': 'abc'}, []),
        ({'dump': 'old'}, ["reload: its load recorded dump 'old', not 'abc'"]),
    ],
    ids=['absent', 'as-expected', 'another-dump'],
)
def test_a_completion_record_must_name_the_dump(
    record: dict[str, Any] | None, expected: list[str]
) -> None:
    """A load that did not finish, or loaded another state of the dump, is named."""
    assert completion_problems('reload', record, {'dump': 'abc'}) == expected


# Verification records.


def test_a_database_name_must_be_a_plain_word(tmp_path: Path) -> None:
    """It names a file in the dump directory."""
    with pytest.raises(CopyError, match='only letters, digits and underscores'):
        verification_path(tmp_path, '../x')


def test_a_postgresql_load_forgets_only_its_own_database(tmp_path: Path) -> None:
    """A MySQL reload forgets every record; a PostgreSQL load only its database's."""
    for database in ('a', 'b'):
        write_verification(tmp_path, database, {})
    forget_verifications(tmp_path, 'a')
    assert sorted(p.name for p in (tmp_path / 'verified').iterdir()) == ['b.json']


def test_a_mysql_reload_forgets_every_verification(tmp_path: Path) -> None:
    """Every PostgreSQL copy's verification compared with the reload."""
    for database in ('a', 'b'):
        write_verification(tmp_path, database, {})
    forget_verifications(tmp_path)
    assert list((tmp_path / 'verified').iterdir()) == []


def test_a_verified_copy_is_returned(tmp_path: Path) -> None:
    """Its fields come from the record and the call."""
    directory = _dump_dir(tmp_path)
    write_verification(directory, 'opus_probe', _verified(directory, text_collation='en_US'))
    assert read_verified_copy(directory, 'opus_probe') == VerifiedCopy(
        directory=directory,
        source_schema='s',
        reload_schema='s_reload',
        database='opus_probe',
        text_collation='en_US',
        profile_path=directory / 'text_profile.json',
        profile_sha256=file_digest(directory / 'text_profile.json'),
        loads={'reload': {'dump': 'r'}, 'postgresql': {'dump': 'p'}},
        data_directory=Path('/pg/data'),
    )


def test_a_verification_that_names_no_server_is_refused(tmp_path: Path) -> None:
    """With two PostgreSQL installations, a copy is bound to the server it was verified on."""
    directory = _dump_dir(tmp_path)
    record = _verified(directory)
    del record['data_directory']
    write_verification(directory, 'opus_probe', record)
    with pytest.raises(CopyError, match='names no PostgreSQL server it was made on: run python'):
        read_verified_copy(directory, 'opus_probe')


def test_an_unverified_database_is_refused_with_the_command(tmp_path: Path) -> None:
    """The message says what to run."""
    directory = _dump_dir(tmp_path)
    with pytest.raises(CopyError, match='holds no verification of database opus_x: run python'):
        read_verified_copy(directory, 'opus_x')


def test_a_verification_that_found_a_difference_is_refused(tmp_path: Path) -> None:
    """The first difference is named."""
    directory = _dump_dir(tmp_path)
    record = _verified(directory, mismatches=['postgresql: no view v'])
    write_verification(directory, 'opus_probe', record)
    with pytest.raises(CopyError, match='found 1 differences, the first: postgresql: no view v'):
        read_verified_copy(directory, 'opus_probe')


def test_a_dump_changed_since_verification_is_refused(tmp_path: Path) -> None:
    """The fingerprint is taken again."""
    directory = _dump_dir(tmp_path)
    write_verification(directory, 'opus_probe', _verified(directory))
    rows_file(directory, _TABLE.name).write_text('1\tCOISS_10\n', encoding='utf-8')
    with pytest.raises(CopyError, match='has changed since it was verified'):
        read_verified_copy(directory, 'opus_probe')


@pytest.mark.parametrize(('schema', 'refused'), [('s', False), ('s_other', True)])
def test_a_profile_of_another_schema_is_refused(tmp_path: Path, schema: str, refused: bool) -> None:
    """``load-postgresql`` and ``verify`` read the dump's schema, so its profile must be of it."""
    directory = _dump_dir(tmp_path)
    profile = tmp_path / 'named.json'
    profile.write_text(json.dumps({'schema': schema, 'tables': {}}), encoding='utf-8')
    args = argparse.Namespace(profile=profile, dir=directory)
    if refused:
        with pytest.raises(CopyError, match='profiles schema s_other, not s, the schema dumped'):
            _cli._text_profile(args, _DEFINITION)
    else:
        assert _cli._text_profile(args, _DEFINITION)[0] == profile


def test_a_profile_changed_since_verification_is_refused(tmp_path: Path) -> None:
    """The ``upper()`` twins the copy holds follow the profile it was loaded with."""
    directory = _dump_dir(tmp_path)
    write_verification(directory, 'opus_probe', _verified(directory))
    (directory / 'text_profile.json').write_text('{"x": 1}\n', encoding='utf-8')
    with pytest.raises(CopyError, match=r'text profile \S+ has changed since'):
        read_verified_copy(directory, 'opus_probe')


# The PostgreSQL copy's structure, read from a catalog stand-in.


class _Result:
    """Rows a statement returned."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        """Hold the rows."""
        self.rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        """Return every row."""
        return self.rows

    def fetchone(self) -> tuple[Any, ...] | None:
        """Return the first row, or None."""
        return self.rows[0] if len(self.rows) > 0 else None


class _Catalog:
    """A connection that answers each statement by the catalog it names."""

    def __init__(self, answers: dict[str, list[tuple[Any, ...]]]) -> None:
        """Hold each catalog's rows."""
        self.answers = answers

    def __enter__(self) -> _Catalog:
        """Open."""
        return self

    def __exit__(self, *_: object) -> None:
        """Close."""

    def execute(self, statement: str, _parameters: list[Any] | None = None) -> _Result:
        """Return the rows of the first catalog the statement names."""
        return _Result(next(rows for name, rows in self.answers.items() if name in statement))

    def connect(self, _database: str = '') -> _Catalog:
        """Stand in for the server too."""
        return self


def test_each_missing_or_unfinished_object_is_named() -> None:
    """A missing twin, a key that is not unique, an unvalidated foreign key, a missing view."""
    catalog = _Catalog(
        {
            'pg_index': [
                ('obs_child__pkey', True, True, 'btree', ['opus_id']),
                ('obs_child__opus_id__key', False, True, 'btree', ['opus_id']),
            ],
            'pg_constraint': [('obs_child', 'obs_child__id__fkey', False)],
            'pg_views': [],
        }
    )
    assert postgres_structure_problems(catalog, 'db', _DEFINITION, _PROFILE) == [  # type: ignore[arg-type]  # a catalog stand-in
        'postgresql: no index obs_child__opus_id__key__upper',
        'postgresql: no index obs_child__pkey__upper',
        'postgresql: index obs_child__opus_id__key is not unique',
        'postgresql: foreign key obs_child.obs_child__id__fkey is not validated',
        'postgresql: no view v',
    ]


def _index_rows(twin_keys: list[str], method: str = 'btree') -> list[tuple[Any, ...]]:
    """Return the catalog's rows of every index and twin of the table, twins as given."""
    rows: list[tuple[Any, ...]] = [
        ('obs_child__pkey', True, True, 'btree', ['opus_id']),
        ('obs_child__opus_id__key', True, True, 'btree', ['opus_id']),
    ]
    rows += [
        (f'obs_child__{name}__upper', False, True, method, twin_keys)
        for name in ('pkey', 'opus_id__key')
    ]
    return rows


def test_a_complete_copy_has_no_structure_problem() -> None:
    """Every index, twin, validated foreign key and view present, each twin as built."""
    catalog = _Catalog(
        {
            'pg_index': _index_rows(['upper(opus_id::text)']),
            'pg_constraint': [('obs_child', 'obs_child__id__fkey', True)],
            'pg_views': [('v',)],
        }
    )
    assert postgres_structure_problems(catalog, 'db', _DEFINITION, _PROFILE) == []  # type: ignore[arg-type]  # a catalog stand-in


def test_a_twin_of_another_definition_is_named() -> None:
    """A twin by the right name on the plain column, or of another method, is reported."""
    catalog = _Catalog(
        {
            'pg_index': _index_rows(['opus_id'], method='hash'),
            'pg_constraint': [('obs_child', 'obs_child__id__fkey', True)],
            'pg_views': [('v',)],
        }
    )
    assert postgres_structure_problems(catalog, 'db', _DEFINITION, _PROFILE) == [  # type: ignore[arg-type]  # a catalog stand-in
        'postgresql: index obs_child__opus_id__key__upper is a hash index, not btree',
        'postgresql: index obs_child__opus_id__key__upper indexes (opus_id), not (upper("opus_id"))',
        'postgresql: index obs_child__pkey__upper is a hash index, not btree',
        'postgresql: index obs_child__pkey__upper indexes (opus_id), not (upper("opus_id"))',
    ]


def _referencing(name: str, column: str, second: str) -> Table:
    """Return a table whose `column` refers to ``parent``, led by a key on it and `second`."""
    columns = (
        _ID,
        *(Column(each, 'int unsigned', 'int', nullable=False) for each in (column, second)),
    )
    return Table(
        name=name,
        columns=tuple(dict.fromkeys(columns)),
        primary_key=('id',),
        keys=(Key(column, False, (KeyPart(column), KeyPart(second))),),
        foreign_keys=(ForeignKey(column, (column,), 'parent', ('id',), 'CASCADE', 'RESTRICT'),),
        auto_increment=None,
        create_statement='',
        rows=1,
    )


def test_a_foreign_key_is_found_on_its_own_table_not_by_its_name_alone() -> None:
    """``a__b(c)`` and ``a(b__c)`` both name their key ``a__b__c__fkey``: the one key the
    catalog holds, on ``a__b``, does not stand for ``a``'s too. Their keys' indexes are
    named apart, as the layout requires."""
    tables = (_referencing('a__b', 'c', 'id'), _referencing('a', 'b__c', 'x'))
    definition = SchemaDefinition('s', 'utf8mb4', 'utf8mb4_0900_ai_ci', '8.4', tables, ())
    not_text = {'order': 'not_text', 'nullable': False}
    profile = TextProfile.from_json(
        json.dumps(
            {
                'schema': 's',
                'tables': {
                    'a__b': {'id': not_text, 'c': not_text},
                    'a': {'id': not_text, 'b__c': not_text, 'x': not_text},
                },
            }
        )
    )
    catalog = _Catalog(
        {'pg_index': [], 'pg_constraint': [('a__b', 'a__b__c__fkey', True)], 'pg_views': []}
    )
    problems = postgres_structure_problems(catalog, 'db', definition, profile)  # type: ignore[arg-type]  # a catalog stand-in
    assert [line for line in problems if 'foreign key' in line] == [
        'postgresql: no foreign key a.a__b__c__fkey'
    ]


def test_a_collation_the_server_lacks_is_refused() -> None:
    """The message says where to find those it has."""
    with pytest.raises(CopyError, match=r"no collation 'xx_YY' .*pg_collation lists"):
        check_collation(_Catalog({'pg_collation': []}), 'xx_YY')  # type: ignore[arg-type]  # a catalog stand-in


def test_a_collation_to_create_may_not_share_a_name() -> None:
    """A name the database already gives a collation elsewhere is refused, naming where."""
    catalog = _Catalog({'pg_collation': [('pg_catalog',)]})
    with pytest.raises(CopyError, match=r"collation 'C' already, in schema pg_catalog"):
        check_new_collation(catalog, 'C', 's')  # type: ignore[arg-type]  # a catalog stand-in
    check_new_collation(_Catalog({'pg_collation': []}), 'ci', 's')  # type: ignore[arg-type]  # a catalog stand-in


class _Refusing:
    """A connection that refuses ``CREATE COLLATION`` with one error."""

    def __init__(self, error: Exception) -> None:
        """Hold the error and the statements sent."""
        self.error = error
        self.sent: list[str] = []

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        """Stand in for a savepoint."""
        yield

    def execute(self, statement: str) -> None:
        """Record the statement, and fail it if it creates a collation."""
        self.sent.append(statement)
        if statement.startswith('CREATE COLLATION'):
            raise self.error


_CI_AI = TextCollation('ci_ai', icu_locale='und-u-ks-level1', deterministic=False)


def test_a_server_without_icu_is_named() -> None:
    """The server's refusal of an ICU collation as unsupported says what that means."""
    connection = _Refusing(psycopg.errors.FeatureNotSupported('ICU is not supported in this build'))
    with pytest.raises(CopyError, match=r'cannot create ICU collation .*built without ICU'):
        create_collation(connection, 's', _CI_AI)  # type: ignore[arg-type]  # a connection stand-in
    assert connection.sent[0] == "SET LOCAL icu_validation_level = 'error'"


def test_a_locale_icu_refuses_is_named() -> None:
    """Any other refusal names the collation, its locale and the server's reason."""
    connection = _Refusing(psycopg.errors.InvalidParameterValue('could not convert locale'))
    with pytest.raises(CopyError, match=r"'ci_ai' of ICU locale 'und-u-ks-level1': could not"):
        create_collation(connection, 's', _CI_AI)  # type: ignore[arg-type]  # a connection stand-in


def _definition(**changes: Any) -> dict[str, Any]:
    """Return a created collation's definition as the catalog gives it, with changes."""
    row = ('s', 'ci_ai', 'i', 'und-u-ks-level1', False, '153.120')
    definition = collation_definition(row)
    definition.update(changes)
    return definition


def test_a_catalog_row_becomes_a_definition() -> None:
    """The provider letter is named; a collation without a version records None."""
    assert _definition()['provider'] == 'icu'
    assert collation_definition(('pg_catalog', 'C', 'c', 'C', True, None)) == {
        'schema': 'pg_catalog',
        'name': 'C',
        'provider': 'libc',
        'locale': 'C',
        'deterministic': True,
        'version': None,
    }


def _load_record(**changes: Any) -> dict[str, Any]:
    """Return a PostgreSQL completion record naming `_definition`, with changes."""
    record = {'dump': 'x', 'text_collation': 'ci_ai', 'text_collation_definition': _definition()}
    record.update(changes)
    return record


def test_the_text_columns_have_the_collation_recorded() -> None:
    """Every column's collation the one the load recorded: nothing to report."""
    assert collation_problems([_definition()], _load_record()) == []


@pytest.mark.parametrize(
    'change',
    [
        {'deterministic': True},
        {'locale': 'und-u-ks-level2'},
        {'schema': 'public'},
        {'version': '154.1'},
    ],
    ids=['deterministic', 'locale', 'schema', 'version'],
)
def test_a_collation_defined_otherwise_is_a_difference(change: dict[str, Any]) -> None:
    """A collation of the recorded name but another definition is not the one recorded."""
    problems = collation_problems([_definition(), _definition(**change)], _load_record())
    assert len(problems) == 1
    assert problems[0].startswith('postgresql: text columns have collation {')


def test_a_load_that_recorded_no_definition_is_a_difference() -> None:
    """A name alone does not say what the columns compare by."""
    record = _load_record(text_collation_definition=None)
    assert collation_problems([_definition()], record) == [
        "postgresql: its load recorded no definition of its text collation 'ci_ai'; reload it"
    ]


def test_a_definition_of_another_name_is_a_difference() -> None:
    """The name and the definition a load recorded must agree."""
    record = _load_record(text_collation='C')
    assert collation_problems([_definition()], record) == [
        "postgresql: its load recorded text collation 'C' and a definition of 'ci_ai'"
    ]


# The command line.


def test_verify_reads_every_copy_and_names_its_database() -> None:
    """There is no choice of copies; the database defaults to the probe's."""
    args = _cli._parse_arguments(['verify', '--dir', 'copy', '--database', 'opus_probe_coll'])
    default = _cli._parse_arguments(['verify', '--dir', 'copy'])
    assert (args.database, default.database, 'copies' in vars(args)) == (
        'opus_probe_coll',
        'opus_probe',
        False,
    )


def test_the_postgresql_server_is_read_from_server_toml_unless_another_file_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--server-file`` names a second installation's file, its ``~`` expanded."""
    monkeypatch.setenv('HOME', str(tmp_path))
    default = _cli._parse_arguments(['verify', '--dir', 'copy'])
    named = _cli._parse_arguments(['--server-file', '~/pg16.toml', 'verify', '--dir', 'copy'])
    assert (default.server_file, named.server_file) == (SERVER_TOML, tmp_path / 'pg16.toml')


def test_verify_refuses_a_choice_of_copies(capsys: pytest.CaptureFixture[str]) -> None:
    """A verification that leaves a copy out is not offered."""
    with pytest.raises(SystemExit):
        _cli._parse_arguments(['verify', '--dir', 'copy', '--copies', 'source'])
    assert 'unrecognized arguments: --copies source' in capsys.readouterr().err


@pytest.mark.parametrize(
    ('options', 'expected'),
    [
        ([], (False, 'C', None, False)),
        (
            ['--logged-rows', '--text-collation', 'en_US.utf8'],
            (True, 'en_US.utf8', None, False),
        ),
        (
            ['--text-collation', 'ci', '--icu-locale', 'und-u-ks-level1', '--nondeterministic'],
            (False, 'ci', 'und-u-ks-level1', True),
        ),
    ],
    ids=['default', 'logged-linguistic', 'created-nondeterministic'],
)
def test_a_postgresql_load_names_its_form_and_collation(
    options: list[str], expected: tuple[bool, str, str | None, bool]
) -> None:
    """Rows skip the WAL and text is ``C`` unless the options say otherwise."""
    label = ['--scale', 'test', '--side', 'before', '--pr', 'PR-9', '--session', 'copy']
    args = _cli._parse_arguments(['load-postgresql', '--dir', 'copy', *label, *options])
    found = (args.logged_rows, args.text_collation, args.icu_locale, args.nondeterministic)
    assert found == expected


def test_a_nondeterministic_load_without_a_locale_is_refused_before_any_server(
    tmp_path: Path,
) -> None:
    """The command fails naming the missing option, before it reads the dump or a server."""
    directory = tmp_path / 'absent'
    label = ['--scale', 'test', '--side', 'before', '--pr', 'PR-9', '--session', 'copy']
    with pytest.raises(SystemExit, match=r'load-postgresql: .*give its ICU locale'):
        _cli.main(['load-postgresql', '--dir', str(directory), *label, '--nondeterministic'])
