"""The statement capture: what it records, and what its comparer calls a difference.

The recording is tried on stand-ins for the driver's connection and cursor classes, so no
server is needed; the comparer is tried on captures written by hand.
"""

import json
import os
import subprocess  # nosec B404 - the test runs this interpreter on its own test file
import sys
from pathlib import Path
from typing import Any

import pytest

from import_tests.tools.sql_capture import compare, hook


class _Connection:
    """A stand-in for the driver's connection: it sends nothing, and has every wire method."""

    def query(self, statement: bytes) -> None:
        """Pretend to send a statement."""

    def commit(self) -> None:
        """Pretend to commit."""

    def rollback(self) -> None:
        """Pretend to roll back."""


class _Cursor:
    """A stand-in for the driver's cursor, which sends through its connection."""

    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    def execute(self, query: str, args: Any = None) -> None:
        """Send the statement with its parameters filled in, as the driver does."""
        self.connection.query((query % tuple(args or ())).encode())

    def executemany(self, query: str, args: Any) -> None:
        """Send one statement per parameter set, as the driver's fallback does."""
        for one in args:
            self.execute(query, one)


def _records(directory: Path) -> list[dict[str, Any]]:
    """Return every record every process file in a directory holds, headers left out."""
    return [
        record
        for path in sorted(directory.glob('*.jsonl'))
        for record in map(json.loads, path.read_text().splitlines())
        if 'process' not in record
    ]


@pytest.fixture
def stand_ins(tmp_path: Path) -> tuple[type, type, Path]:
    """Install the hook on fresh stand-in classes; return them and the capture directory."""
    connection_class = type('Connection', (_Connection,), {})
    cursor_class = type('Cursor', (_Cursor,), {})
    hook.install(connection_class, cursor_class, str(tmp_path))
    return connection_class, cursor_class, tmp_path


def test_a_statement_is_recorded_once_with_its_text_and_parameters(
    stand_ins: tuple[type, type, Path],
) -> None:
    """The cursor's record is the statement as written; the wire send it ends in adds none."""
    connection_class, cursor_class, directory = stand_ins
    cursor_class(connection_class()).execute('SELECT %s, %s', (1, 'a'))

    (record,) = _records(directory)
    # pytest keeps the id of the test it is running in this variable.
    assert record['test'] == os.environ[hook.CURRENT_TEST_ENV_VAR]
    assert record['test'].endswith(' (call)')
    assert record['kind'] == hook.KIND_EXECUTE
    assert record['sql'] == 'SELECT %s, %s'
    assert record['params'] == "(1, 'a')"


def test_executemany_is_one_record_however_many_statements_it_sends(
    stand_ins: tuple[type, type, Path],
) -> None:
    """The batch is the statement, so a driver that loops or batches records the same."""
    connection_class, cursor_class, directory = stand_ins
    cursor_class(connection_class()).executemany('INSERT %s', [(1,), (2,), (3,)])

    (record,) = _records(directory)
    assert record['kind'] == hook.KIND_EXECUTEMANY
    assert record['params'] == '[(1,), (2,), (3,)]'


def test_a_statement_sent_past_the_cursor_is_recorded_as_a_wire_query(
    stand_ins: tuple[type, type, Path],
) -> None:
    """A send that no cursor method made is the one a bypass would be, and it shows."""
    connection_class, _, directory = stand_ins
    connection_class().query(b'SELECT 1')

    (record,) = _records(directory)
    assert record['kind'] == hook.KIND_WIRE_PREFIX + 'query'
    assert record['sql'] == 'SELECT 1'


def test_transaction_controls_are_recorded_in_order_with_the_statements(
    stand_ins: tuple[type, type, Path],
) -> None:
    """A commit or a rollback is a command on the wire, and its place in the stream counts."""
    connection_class, cursor_class, directory = stand_ins
    connection = connection_class()
    cursor_class(connection).execute('UPDATE t SET a = %s', (1,))
    connection.commit()
    connection.rollback()

    assert [record['kind'] for record in _records(directory)] == [
        hook.KIND_EXECUTE,
        hook.KIND_WIRE_PREFIX + 'commit',
        hook.KIND_WIRE_PREFIX + 'rollback',
    ]


def test_each_connection_is_numbered_in_the_order_it_is_first_used(
    stand_ins: tuple[type, type, Path],
) -> None:
    """A connection's number is its place among the process's, not a memory address."""
    connection_class, cursor_class, directory = stand_ins
    first, second = connection_class(), connection_class()
    cursor_class(second).execute('SELECT 2')
    cursor_class(first).execute('SELECT 1')
    cursor_class(second).execute('SELECT 3')

    assert [(record['conn'], record['sql']) for record in _records(directory)] == [
        (1, 'SELECT 2'),
        (2, 'SELECT 1'),
        (1, 'SELECT 3'),
    ]


def _write_capture(directory: Path, *streams: list[tuple[str, str, str, str]]) -> Path:
    """Write a capture of one process, each stream a connection.

    Parameters:
        directory: Where the capture goes.
        streams: The statements of each connection, each as (test, kind, text, parameters).

    Returns:
        The directory.
    """
    directory.mkdir()
    lines = [json.dumps({'process': {'pid': 1, 'argv': ['/anywhere/opus_import/__main__.py']}})]
    for number, stream in enumerate(streams, start=1):
        lines.extend(
            json.dumps({'test': test, 'conn': number, 'kind': kind, 'sql': sql, 'params': params})
            for test, kind, sql, params in stream
        )
    (directory / '1-1.jsonl').write_text('\n'.join(lines) + '\n')
    return directory


def _statement(sql: str, params: str = '()') -> tuple[str, str, str, str]:
    """Return a record's fields, for one test."""
    return ('t::a (call)', hook.KIND_EXECUTE, sql, params)


def test_equal_captures_are_equal_though_what_varies_between_runs_does_not(
    tmp_path: Path,
) -> None:
    """The schema's process id, a clock reading, the temporary directory and a scratch
    file's random name are replaced."""
    first = _write_capture(
        tmp_path / 'a',
        [
            _statement('USE `opus_import_test_111`'),
            _statement('INSERT INTO t VALUES (%s)', '(datetime.datetime(2026, 1, 2, 3, 4, 5),)'),
            _statement('LOAD DATA', "('/tmp/pytest-of-me/pytest-3/x/rows.tsv',)"),
            _statement('LOAD DATA', "['/tmp/round_trip_ab12cd_x.tsv']"),
        ],
    )
    second = _write_capture(
        tmp_path / 'b',
        [
            _statement('USE `opus_import_test_222`'),
            _statement('INSERT INTO t VALUES (%s)', '(datetime.datetime(2027, 6, 7, 8, 9, 10),)'),
            _statement('LOAD DATA', "('/tmp/pytest-of-you/pytest-9/x/rows.tsv',)"),
            _statement('LOAD DATA', "['/tmp/round_trip_zz99yy88.tsv']"),
        ],
    )

    assert compare.compare(compare.load_capture(first), compare.load_capture(second)) == []


def test_a_one_character_change_names_the_test_and_the_statement(tmp_path: Path) -> None:
    """The report shows the statement of each side, under the test that sent it."""
    first = _write_capture(tmp_path / 'a', [_statement('SELECT a FROM t'), _statement('X')])
    second = _write_capture(tmp_path / 'b', [_statement('SELECT b FROM t'), _statement('X')])
    one, two = compare.load_capture(first), compare.load_capture(second)

    (difference,) = compare.compare(one, two)

    assert difference.test == 't::a (call)'
    assert difference.only_a == ('execute\tSELECT a FROM t\t()',)
    assert difference.only_b == ('execute\tSELECT b FROM t\t()',)
    assert 't::a (call)' in compare.report(one, two, [difference])


def test_a_connection_id_given_to_kill_is_not_a_difference(tmp_path: Path) -> None:
    """The server's id for a connection, in the statement or as its parameter, is replaced;
    another parameter of the same shape is not."""
    first = _write_capture(
        tmp_path / 'a',
        [_statement('KILL 41'), _statement('KILL %s', '[33184]'), _statement('SELECT %s', '[7]')],
    )
    second = _write_capture(
        tmp_path / 'b',
        [_statement('KILL 97'), _statement('KILL %s', '[37565]'), _statement('SELECT %s', '[8]')],
    )

    (difference,) = compare.compare(compare.load_capture(first), compare.load_capture(second))

    assert difference.only_a == ('execute\tSELECT %s\t[7]',)


def test_a_changed_parameter_is_a_difference(tmp_path: Path) -> None:
    """The parameters are compared as the text is."""
    first = _write_capture(tmp_path / 'a', [_statement('SELECT %s', '(1,)')])
    second = _write_capture(tmp_path / 'b', [_statement('SELECT %s', '(2,)')])

    assert len(compare.compare(compare.load_capture(first), compare.load_capture(second))) == 1


def test_the_order_within_a_connection_matters_and_the_order_of_connections_does_not(
    tmp_path: Path,
) -> None:
    """Two connections race, so which sent first is nothing the code decides."""
    one, two = [_statement('SELECT 1')], [_statement('SELECT 2'), _statement('SELECT 3')]
    forward = _write_capture(tmp_path / 'a', one, two)
    swapped = _write_capture(tmp_path / 'b', two, one)
    reordered = _write_capture(
        tmp_path / 'c', one, [_statement('SELECT 3'), _statement('SELECT 2')]
    )
    base = compare.load_capture(forward)

    assert compare.compare(base, compare.load_capture(swapped)) == []
    assert len(compare.compare(base, compare.load_capture(reordered))) > 0


def test_a_stream_or_a_test_one_side_lacks_is_a_difference(tmp_path: Path) -> None:
    """An added connection, and a test that sent nothing, are not overlooked."""
    first = _write_capture(tmp_path / 'a', [_statement('SELECT 1')])
    second = _write_capture(
        tmp_path / 'b',
        [_statement('SELECT 1')],
        [_statement('SELECT 2')],
        [('t::other (call)', hook.KIND_EXECUTE, 'SELECT 9', '()')],
    )

    notes = {
        d.note for d in compare.compare(compare.load_capture(first), compare.load_capture(second))
    }

    assert notes == {
        'a stream only the second capture has',
        'the test is only in the second capture',
    }


def test_the_command_exits_one_when_the_captures_differ(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Zero for equal captures, one for different ones, with the report on standard output."""
    first = _write_capture(tmp_path / 'a', [_statement('SELECT 1')])
    same = _write_capture(tmp_path / 'b', [_statement('SELECT 1')])
    other = _write_capture(tmp_path / 'c', [_statement('SELECT 2')])

    assert compare.main([str(first), str(same)]) == 0
    assert 'the captures are equal' in capsys.readouterr().out
    assert compare.main([str(first), str(other)]) == 1
    assert 'SELECT 2' in capsys.readouterr().out


def test_only_the_asked_for_number_of_differences_is_printed_in_full(tmp_path: Path) -> None:
    """The summary counts every difference and says how many the listing leaves out."""
    first = _write_capture(tmp_path / 'a', *([_statement(f'SELECT {n}')] for n in range(3)))
    second = _write_capture(tmp_path / 'b', *([_statement(f'SELECT {n + 10}')] for n in range(3)))
    one, two = compare.load_capture(first), compare.load_capture(second)
    differences = compare.compare(one, two)

    text = compare.report(one, two, differences, shown=1)

    assert f'{len(differences)} differences in 1 tests' in text
    assert f'... {len(differences) - 1} more differences not shown' in text


def test_lock_names_are_compared_as_which_lock_is_which(tmp_path: Path) -> None:
    """Two runs name their locks differently; two locks stay two and one lock stays one."""
    first = _write_capture(
        tmp_path / 'a',
        [
            _statement('SELECT GET_LOCK(%s, -1)', "['opus:" + 'a' * 40 + "']"),
            _statement('SELECT GET_LOCK(%s, -1)', "['opus:" + 'b' * 40 + "']"),
            _statement('SELECT RELEASE_LOCK(%s)', "['opus:" + 'a' * 40 + "']"),
        ],
    )
    renamed = _write_capture(
        tmp_path / 'b',
        [
            _statement('SELECT GET_LOCK(%s, -1)', "['opus:" + '1' * 40 + "']"),
            _statement('SELECT GET_LOCK(%s, -1)', "['opus:" + '2' * 40 + "']"),
            _statement('SELECT RELEASE_LOCK(%s)', "['opus:" + '1' * 40 + "']"),
        ],
    )
    swapped = _write_capture(
        tmp_path / 'c',
        [
            _statement('SELECT GET_LOCK(%s, -1)', "['opus:" + '1' * 40 + "']"),
            _statement('SELECT GET_LOCK(%s, -1)', "['opus:" + '2' * 40 + "']"),
            _statement('SELECT RELEASE_LOCK(%s)', "['opus:" + '2' * 40 + "']"),
        ],
    )
    base = compare.load_capture(first)

    assert compare.compare(base, compare.load_capture(renamed)) == []
    assert len(compare.compare(base, compare.load_capture(swapped))) == 1


def test_the_order_of_a_previews_images_is_not_a_difference_but_the_images_are(
    tmp_path: Path,
) -> None:
    """The images come from a set, so only which ones there are is compared."""

    def preview(*urls: str) -> list[tuple[str, str, str, str]]:
        document = json.dumps({'viewables': [{'width': 1, 'url': url} for url in urls]})
        return [_statement('INSERT INTO obs_preview VALUES (%s)', repr([document]))]

    first = _write_capture(tmp_path / 'a', preview('a.jpg', 'b.jpg'))
    reordered = _write_capture(tmp_path / 'b', preview('b.jpg', 'a.jpg'))
    other = _write_capture(tmp_path / 'c', preview('a.jpg', 'c.jpg'))
    base = compare.load_capture(first)

    assert compare.compare(base, compare.load_capture(reordered)) == []
    assert len(compare.compare(base, compare.load_capture(other))) == 1


def test_a_timing_dependent_test_is_compared_by_the_statement_texts_it_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Which process sent what, in what order and how often does not matter there, and a
    run that stopped short of the other's texts is not different; each sending a text the
    other did not is."""
    monkeypatch.setattr(compare, 'TIMING_DEPENDENT_TESTS', frozenset({'t::a'}))
    first = _write_capture(
        tmp_path / 'a', [_statement('SELECT 1', '(1,)'), _statement('SELECT 2')], [_statement('X')]
    )
    shuffled = _write_capture(
        tmp_path / 'b',
        [_statement('X')],
        [_statement('SELECT 2'), _statement('SELECT 1', '(7,)'), _statement('SELECT 1', '(8,)')],
    )
    shorter = _write_capture(tmp_path / 'c', [_statement('SELECT 1')])
    longer = _write_capture(
        tmp_path / 'd',
        [_statement('SELECT 1'), _statement('SELECT 2'), _statement('X')],
        [_statement('Y')],
    )
    different = _write_capture(tmp_path / 'e', [_statement('SELECT 1'), _statement('Z')])
    base = compare.load_capture(first)

    assert compare.compare(base, compare.load_capture(shuffled)) == []
    assert compare.compare(base, compare.load_capture(shorter)) == []
    assert compare.compare(base, compare.load_capture(longer)) == []
    (difference,) = compare.compare(base, compare.load_capture(different))
    assert difference.only_b == ('execute\tZ\t()',)


def _write_capture_under(directory: Path, basetemp: str | None, *spellings: str) -> Path:
    """Write a capture of a run under a base temporary directory, with or without its record.

    The process's command line, a statement's text and a parameter each hold the directory.

    Parameters:
        directory: Where the capture goes.
        basetemp: The directory the run's paths start with.
        spellings: What the run record lists; none writes no record.

    Returns:
        The directory.
    """
    _write_capture(
        directory,
        [
            _statement(f"LOAD DATA LOCAL INFILE '{basetemp}/main0/rows.tsv'"),
            _statement('INSERT INTO t VALUES (%s)', f"['{basetemp}/main0/logs/import.log']"),
        ],
    )
    path = directory / '1-1.jsonl'
    _, *rest = path.read_text().splitlines()
    argv = ['/anywhere/pytest/__main__.py', 'import_tests', f'--basetemp={basetemp}']
    path.write_text('\n'.join([json.dumps({'process': {'pid': 1, 'argv': argv}}), *rest]) + '\n')
    if spellings:
        record = {hook.RUN_RECORD_BASETEMP: list(spellings)}
        (directory / hook.RUN_RECORD_FILE).write_text(json.dumps(record))
    return directory


def test_the_recorded_base_temporary_directory_is_replaced_wherever_it_appears(
    tmp_path: Path,
) -> None:
    """Two runs under different --basetemp directories are equal, each replacement counted:
    two in the statements and one in the command line."""
    first = _write_capture_under(tmp_path / 'a', '/scratch/run_a', '/scratch/run_a')
    second = _write_capture_under(tmp_path / 'b', '/elsewhere/b', '/elsewhere/b')
    one, two = compare.load_capture(first), compare.load_capture(second)

    assert compare.compare(one, two) == []
    assert one.applications[compare.RECORDED_BASETEMP_NAMING] == 3
    assert two.applications[compare.RECORDED_BASETEMP_NAMING] == 3
    text = compare.report(one, two, [])
    assert f'  {compare.RECORDED_BASETEMP_NAMING}: 3, 3' in text


def test_without_a_run_record_a_chosen_base_temporary_directory_is_a_difference(
    tmp_path: Path,
) -> None:
    """Nothing is guessed from the text: an unrecorded directory stays as it was sent."""
    first = _write_capture_under(tmp_path / 'a', '/scratch/run_a')
    second = _write_capture_under(tmp_path / 'b', '/elsewhere/b')
    one, two = compare.load_capture(first), compare.load_capture(second)

    assert compare.compare(one, two) != []
    assert one.applications[compare.RECORDED_BASETEMP_NAMING] == 0


def test_a_spelling_inside_another_is_replaced_after_it(tmp_path: Path) -> None:
    """The longest spelling goes first, so a resolved path that extends the one given on
    the command line is replaced whole rather than leaving its tail."""
    first = _write_capture_under(
        tmp_path / 'a', '/scratch/run/real', '/scratch/run', '/scratch/run/real'
    )
    second = _write_capture_under(tmp_path / 'b', '/elsewhere/b', '/elsewhere/b')

    assert compare.compare(compare.load_capture(first), compare.load_capture(second)) == []


def test_the_plugin_records_the_base_temporary_directory(tmp_path: Path) -> None:
    """A run of pytest with the plugin writes the run record, and refuses to write a second
    run into the same directory."""
    pytest.importorskip('MySQLdb')
    root = Path(__file__).resolve().parents[2]
    capture = tmp_path / 'capture'
    capture.mkdir()
    basetemp = tmp_path / 'base'
    (tmp_path / 'test_one.py').write_text('def test_one() -> None:\n    pass\n')
    (tmp_path / 'pytest.ini').write_text('[pytest]\n')
    environment = {
        **os.environ,
        hook.CAPTURE_DIR_ENV_VAR: str(capture),
        'PYTHONPATH': os.pathsep.join([str(root), str(root / 'src')]),
    }
    command = [
        sys.executable,
        '-m',
        'pytest',
        '-q',
        '-p',
        'no:cacheprovider',
        '-p',
        'import_tests.tools.sql_capture.plugin',
        '-c',
        str(tmp_path / 'pytest.ini'),
        f'--basetemp={basetemp}',
        str(tmp_path / 'test_one.py'),
    ]

    first = subprocess.run(  # nosec B603 - this interpreter and the test's own file
        command, env=environment, capture_output=True, text=True, check=False
    )

    assert first.returncode == 0, first.stdout + first.stderr
    record = json.loads((capture / hook.RUN_RECORD_FILE).read_text())
    assert record == {hook.RUN_RECORD_BASETEMP: [str(basetemp.resolve())]}
    again = subprocess.run(  # nosec B603 - this interpreter and the test's own file
        command, env=environment, capture_output=True, text=True, check=False
    )
    assert again.returncode != 0
    assert 'already holds a capture' in again.stdout + again.stderr
