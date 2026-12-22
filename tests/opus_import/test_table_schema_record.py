"""Tie `opus_import.schema_version.SCHEMA_VERSION` to the data files that shape the tables.

The import creates and fills OPUS tables from data files that ship with the release, and a
release serves a database only if the database records the release's `SCHEMA_VERSION`. A
change to those files that a database imported before it does not have therefore has to
raise the version, or the old database is served as if it matched. Nothing in the code
connects the files to the number, so this test does.

``tests/opus_import/fixtures/table_schema_record.json`` records a state: the
`SCHEMA_VERSION` it was recorded under and a digest of each file. The test fails when the
set of files, any file's digest or the version differs from the record, and its message
names what differs. When files differ under an unchanged version it asks the question
only a person can answer -- does a database imported before the change have what the
change needs: its columns, their types, its keys, its contents? If not, the version is
raised. Either way the state is recorded again, with::

    OPUS_CONFIG=tests/fixtures/opus_ci.toml pytest \\
        tests/opus_import/test_table_schema_record.py --regenerate-table-schema-record

The test cannot tell whether the answer was right, or whether it was asked at all before
the command was run: it makes the change impossible to land without a regenerated record,
which shows in the change's diff beside the schema edit, and so in its review.

What it covers: every ``*.json`` file in the packaged ``table_schemas`` directory -- each
table's schema, the surface geometry template as written (before a body's name is put in),
``param_info_ranges.json``, and ``internal_def_product_types.json``, whose entries become
rows of ``definitions`` -- and every ``*.csv`` file in the packaged ``dictionary_data``
directory, which holds the rows of the ``contexts`` table. What it does not cover is
anything Python decides: which tables an import creates, the bodies the surface geometry
template is filled in for, how a database brand renders a field type, key or constraint as
DDL, and the contents computed from the holdings. The import reads only ``.json`` files
from ``table_schemas``, so the directory's other files are not covered either.

A digest is of what the file's loader returns, not of its bytes. A JSON file is digested
as the value `json.loads` makes of it, written back out compactly with its keys in the
order the file gives them, so a change of indentation or line breaks does not count, and a
change of order does: a list's order is the order of a table's columns, and a
``param_info_ranges.json`` entry is stored in ``param_info`` as JSON text in its own key
order. A note key such as ``comment`` counts like any other key, although nothing reads
it, so the digest does not depend on knowing which keys the code reads. A CSV file is
digested as the rows `csv.reader` makes of it.
"""

from __future__ import annotations

import csv
import fnmatch
import hashlib
import io
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from opus_import.import_util import DICTIONARY_DATA_DIR
from opus_import.importdb.definition import TABLE_SCHEMA_DIR
from opus_import.schema_version import SCHEMA_VERSION

if TYPE_CHECKING:
    from importlib.resources.abc import Traversable

#: The recorded state, relative to the repository root, as messages name it.
_RECORD_NAME = 'tests/opus_import/fixtures/table_schema_record.json'

#: The recorded state.
_RECORD = Path(__file__).parents[2] / _RECORD_NAME

#: The pytest option that rewrites the record instead of checking it.
_REGENERATE_OPTION = '--regenerate-table-schema-record'

#: The command that rewrites the record, run from the repository root.
_REGENERATE_COMMAND = (
    'OPUS_CONFIG=tests/fixtures/opus_ci.toml pytest '
    f'tests/opus_import/test_table_schema_record.py {_REGENERATE_OPTION}'
)


def _csv_rows(text: str) -> list[list[str]]:
    """Return the rows `csv.reader` reads from a CSV file's text.

    Parameters:
        text: The file's text.

    Returns:
        Each row's fields.
    """
    return list(csv.reader(io.StringIO(text)))


#: The recorded files: a packaged directory, the pattern the names of its files read by
#: the import match, and the loader that turns such a file's text into what is digested.
_RECORDED_FILES: tuple[tuple[Traversable, str, Callable[[str], object]], ...] = (
    (TABLE_SCHEMA_DIR, '*.json', json.loads),
    (DICTIONARY_DATA_DIR, '*.csv', _csv_rows),
)


@dataclass(frozen=True)
class _SchemaState:
    """The schema version and the digests of the files that shape the tables.

    Attributes:
        version: A `SCHEMA_VERSION`.
        digests: Each file's digest, keyed by its directory and name, such as
            ``table_schemas/obs_general.json``.
    """

    version: int
    digests: dict[str, str]


def _digest(text: str, loader: Callable[[str], object]) -> str:
    """Return the digest of what a loader reads from a file's text.

    Parameters:
        text: The file's text.
        loader: What turns the text into the value the import uses.

    Returns:
        The SHA-256 of the value written as compact JSON, in hexadecimal. Two texts have
        the same digest when their loaded values write out as the same compact JSON.
    """
    canonical = json.dumps(loader(text), ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _current_state() -> _SchemaState:
    """Return this checkout's `SCHEMA_VERSION` and the digests of its recorded files.

    Returns:
        The state, with a digest for each file `_RECORDED_FILES` names.
    """
    digests = {
        f'{directory.name}/{entry.name}': _digest(entry.read_text(encoding='utf-8'), loader)
        for directory, pattern, loader in _RECORDED_FILES
        for entry in directory.iterdir()
        if entry.is_file() and fnmatch.fnmatch(entry.name, pattern)
    }
    return _SchemaState(SCHEMA_VERSION, digests)


def _record_text(state: _SchemaState) -> str:
    """Return the text of a record of a state.

    Parameters:
        state: The state to record.

    Returns:
        JSON with ``schema_version`` and ``digests`` members, sorted, one member to a line.
    """
    record = {'schema_version': state.version, 'digests': state.digests}
    return json.dumps(record, indent=1, sort_keys=True) + '\n'


def _parse_record(text: str) -> _SchemaState:
    """Return the state a record's text holds.

    Parameters:
        text: Text `_record_text` wrote.

    Returns:
        The recorded state.
    """
    record = json.loads(text)
    return _SchemaState(record['schema_version'], record['digests'])


def _differences(recorded: _SchemaState, current: _SchemaState) -> str | None:
    """Say how the current state differs from the recorded one, and what to do about it.

    Parameters:
        recorded: The state the record holds.
        current: The checkout's state.

    Returns:
        None when the two are equal. Otherwise a message naming each file added, removed
        or changed, and the recorded and current versions when they differ. When files
        differ and the version does not, the message asks whether the version must be
        raised. It ends with the command that records the current state.
    """
    recorded_names = recorded.digests.keys()
    current_names = current.digests.keys()
    lines = [f'    added: {name}' for name in sorted(current_names - recorded_names)]
    lines += [f'    removed: {name}' for name in sorted(recorded_names - current_names)]
    lines += [
        f'    changed: {name}'
        for name in sorted(current_names & recorded_names)
        if current.digests[name] != recorded.digests[name]
    ]
    files_differ = len(lines) > 0
    if current.version != recorded.version:
        lines.append(
            f'    SCHEMA_VERSION: recorded under {recorded.version}, and it is {current.version}'
        )
    if len(lines) == 0:
        return None
    message = [f'The table schemas differ from {_RECORD_NAME}:', *lines]
    if files_differ and current.version == recorded.version:
        message.append(
            f'SCHEMA_VERSION is still {current.version}. If a database imported before '
            'this change does not have what the change needs (a column, its type, a key, '
            'contents), raise SCHEMA_VERSION in src/opus_import/schema_version.py, so that '
            'such a database is refused and the release is deployed with a fresh import; '
            'if such a database still serves this release correctly, keep it.'
        )
    message.append(
        f'Then record the state, from the repository root, with:\n    {_REGENERATE_COMMAND}'
    )
    return '\n'.join(message)


def test_the_table_schemas_are_the_ones_recorded(request: pytest.FixtureRequest) -> None:
    """The recorded files and `SCHEMA_VERSION` are as the record holds them.

    With the regenerating option the record is rewritten instead, and the test skips.
    """
    current = _current_state()
    if request.config.getoption(_REGENERATE_OPTION):
        _RECORD.write_text(_record_text(current), encoding='utf-8')
        pytest.skip(f'regenerated {_RECORD_NAME}')
    problem = _differences(_parse_record(_RECORD.read_text(encoding='utf-8')), current)
    if problem is not None:
        pytest.fail(problem, pytrace=False)


#: A made-up recorded state for the tests of `_differences`.
_RECORDED = _SchemaState(3, {'table_schemas/a.json': 'aaa', 'table_schemas/b.json': 'bbb'})


def test_equal_states_have_no_differences() -> None:
    """A state equal to the record has nothing to report."""
    current = _SchemaState(3, {'table_schemas/b.json': 'bbb', 'table_schemas/a.json': 'aaa'})

    assert _differences(_RECORDED, current) is None


@pytest.mark.parametrize(
    ('current', 'line'),
    [
        (
            _SchemaState(3, {**_RECORDED.digests, 'dictionary_data/c.csv': 'ccc'}),
            '    added: dictionary_data/c.csv',
        ),
        (_SchemaState(3, {'table_schemas/a.json': 'aaa'}), '    removed: table_schemas/b.json'),
        (
            _SchemaState(3, {'table_schemas/a.json': 'aaa', 'table_schemas/b.json': 'xxx'}),
            '    changed: table_schemas/b.json',
        ),
        (_SchemaState(4, _RECORDED.digests), '    SCHEMA_VERSION: recorded under 3, and it is 4'),
    ],
    ids=['added', 'removed', 'changed', 'version'],
)
def test_differences_names_what_differs(current: _SchemaState, line: str) -> None:
    """Each kind of difference is named on a line of its own."""
    message = _differences(_RECORDED, current)

    assert message is not None
    assert line in message.splitlines()


@pytest.mark.parametrize(
    ('current', 'asks'),
    [
        (_SchemaState(3, {'table_schemas/a.json': 'aaa'}), True),
        (_SchemaState(4, {'table_schemas/a.json': 'aaa'}), False),
        (_SchemaState(4, _RECORDED.digests), False),
    ],
    ids=['files-differ', 'files-and-version-differ', 'version-differs'],
)
def test_differences_asks_about_the_version_only_when_it_is_unchanged(
    current: _SchemaState, asks: bool
) -> None:
    """The version question is asked of a file change the version was not raised for."""
    message = _differences(_RECORDED, current)

    assert message is not None
    assert ('If a database imported before this change' in message) is asks


@pytest.mark.parametrize(
    'current',
    [_SchemaState(3, {'table_schemas/a.json': 'aaa'}), _SchemaState(4, _RECORDED.digests)],
    ids=['files-differ', 'version-differs'],
)
def test_differences_ends_with_the_regenerating_command(current: _SchemaState) -> None:
    """Every message ends with the command that records the current state."""
    message = _differences(_RECORDED, current)

    assert message is not None
    assert message.endswith(f'\n    {_REGENERATE_COMMAND}')


def test_differences_message_in_full() -> None:
    """The whole message for a changed file, as a developer reads it."""
    current = _SchemaState(3, {'table_schemas/a.json': 'xxx', 'table_schemas/b.json': 'bbb'})

    assert _differences(_RECORDED, current) == (
        'The table schemas differ from tests/opus_import/fixtures/table_schema_record.json:\n'
        '    changed: table_schemas/a.json\n'
        'SCHEMA_VERSION is still 3. If a database imported before this change does not '
        'have what the change needs (a column, its type, a key, contents), raise '
        'SCHEMA_VERSION in src/opus_import/schema_version.py, so that such a database is '
        'refused and the release is deployed with a fresh import; if such a database '
        'still serves this release correctly, keep it.\n'
        'Then record the state, from the repository root, with:\n'
        '    OPUS_CONFIG=tests/fixtures/opus_ci.toml pytest '
        'tests/opus_import/test_table_schema_record.py --regenerate-table-schema-record'
    )


@pytest.mark.parametrize(
    ('first', 'second', 'loader'),
    [
        ('[{"a": 1, "b": [2, 3]}]', '[\n  {"a":1,\n   "b":[2,3]}\n]\n', json.loads),
        ('x,"y z",w\r\nq,r,s\r\n', 'x,y z,w\nq,r,s\n', _csv_rows),
    ],
    ids=['json-layout', 'csv-quoting-and-line-ends'],
)
def test_a_digest_ignores_what_the_loader_does_not_see(
    first: str, second: str, loader: Callable[[str], object]
) -> None:
    """Text that loads to the same value has the same digest."""
    assert _digest(first, loader) == _digest(second, loader)


@pytest.mark.parametrize(
    ('first', 'second', 'loader'),
    [
        ('{"a": 1, "b": 2}', '{"b": 2, "a": 1}', json.loads),
        ('[{"a": 1}, {"b": 2}]', '[{"b": 2}, {"a": 1}]', json.loads),
        ('[{"a": 1}]', '[{"a": 1.0}]', json.loads),
        ('x,y,z\n', 'x,y ,z\n', _csv_rows),
    ],
    ids=['json-key-order', 'json-list-order', 'json-number-type', 'csv-field'],
)
def test_a_digest_sees_what_the_loader_sees(
    first: str, second: str, loader: Callable[[str], object]
) -> None:
    """Text that loads to a different value, or to keys in another order, differs."""
    assert _digest(first, loader) != _digest(second, loader)


def test_a_record_reads_back_as_the_state_it_records() -> None:
    """Writing a state and reading it back is the identity."""
    assert _parse_record(_record_text(_RECORDED)) == _RECORDED
