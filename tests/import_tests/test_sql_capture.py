"""The statement capture: what it records.

The recording is tried on stand-ins for the driver's connection and cursor classes, so no
server is needed. What the comparer does with a capture is tried in
``test_sql_capture_compare.py`` and ``test_sql_capture_timing.py``.
"""

import atexit
import gzip
import json
import os
import subprocess  # nosec B404 - the test runs this interpreter on its own test file
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from import_tests.tools.sql_capture import hook


class _Connection:
    """A stand-in for the driver's connection: it sends nothing, and has every wire method."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Take a connection's arguments and do nothing with them."""

    def query(self, statement: bytes) -> None:
        """Pretend to send a statement."""

    def commit(self) -> None:
        """Pretend to commit."""

    def rollback(self) -> None:
        """Pretend to roll back."""

    def close(self) -> None:
        """Pretend to close."""

    def change_user(self, *args: Any, **kwargs: Any) -> None:
        """Pretend to log in as another user: the driver's takes ``user, passwd, db``."""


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


def _records(directory: Path, *, connects: bool = False) -> list[dict[str, Any]]:
    """Return the records every process file in a directory holds, headers left out.

    Parameters:
        directory: The capture directory.
        connects: Whether to keep the records a connection's constructor wrote.
    """
    return [
        record
        for path in sorted(directory.glob('*.jsonl'))
        for record in map(json.loads, path.read_text().splitlines())
        if hook.PROCESS_KEY not in record
        and hook.EXIT_KEY not in record
        and (connects or record['kind'] != hook.KIND_CONNECT)
    ]


@pytest.fixture
def exits(monkeypatch: pytest.MonkeyPatch) -> list[Callable[[], None]]:
    """Keep the hook's exit handlers out of this process: return them instead.

    ``os._exit`` is put back after the test, and what the hook registers to run at exit is
    collected rather than registered.
    """
    handlers: list[Callable[[], None]] = []

    def register(function: Callable[..., None], *args: Any) -> None:
        handlers.append(lambda: function(*args))

    monkeypatch.setattr(atexit, 'register', register)
    monkeypatch.setattr(os, '_exit', os._exit)
    return handlers


@pytest.fixture
def stand_ins(tmp_path: Path, exits: list[Callable[[], None]]) -> tuple[type, type, Path]:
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


def test_transaction_controls_and_close_are_recorded_in_order_with_the_statements(
    stand_ins: tuple[type, type, Path],
) -> None:
    """A commit, a rollback and a close are commands on the wire, and their place counts."""
    connection_class, cursor_class, directory = stand_ins
    connection = connection_class()
    cursor_class(connection).execute('UPDATE t SET a = %s', (1,))
    connection.commit()
    connection.rollback()
    connection.close()

    assert [record['kind'] for record in _records(directory, connects=True)] == [
        hook.KIND_CONNECT,
        hook.KIND_EXECUTE,
        hook.KIND_WIRE_PREFIX + 'commit',
        hook.KIND_WIRE_PREFIX + 'rollback',
        hook.KIND_WIRE_PREFIX + 'close',
    ]


def test_each_connection_is_numbered_in_the_order_it_is_made(
    stand_ins: tuple[type, type, Path],
) -> None:
    """A connection's number is its place among the process's, not a memory address."""
    connection_class, cursor_class, directory = stand_ins
    first, second = connection_class(), connection_class()
    cursor_class(second).execute('SELECT 2')
    cursor_class(first).execute('SELECT 1')
    cursor_class(second).execute('SELECT 3')

    assert [(record['conn'], record['sql']) for record in _records(directory)] == [
        (2, 'SELECT 2'),
        (1, 'SELECT 1'),
        (2, 'SELECT 3'),
    ]


def test_a_connection_records_its_arguments_but_only_that_a_password_was_given(
    stand_ins: tuple[type, type, Path],
) -> None:
    """The host, user and the rest are recorded; a password, by keyword or by position, is
    `hook.PASSWORD_GIVEN` and its value is nowhere in the capture."""
    connection_class, _, directory = stand_ins
    secret = 'not-a-real-secret-7f3a'
    connection_class(host='db.example', user='opus', passwd=secret, port=3306)
    connection_class('db.example', 'opus', secret)

    by_keyword, by_position = _records(directory, connects=True)
    assert json.loads(by_keyword['params']) == {
        'args': [],
        'kwargs': {
            'host': "'db.example'",
            'passwd': hook.PASSWORD_GIVEN,
            'port': '3306',
            'user': "'opus'",
        },
    }
    assert json.loads(by_position['params'])['args'] == [
        "'db.example'",
        "'opus'",
        hook.PASSWORD_GIVEN,
    ]
    assert all(secret not in path.read_text() for path in directory.iterdir() if path.is_file())


def test_a_change_of_user_records_only_that_a_password_was_given(
    stand_ins: tuple[type, type, Path],
) -> None:
    """``change_user`` is a wire method, and its password, by position or by keyword, is
    `hook.PASSWORD_GIVEN` as the constructor's is."""
    connection_class, _, directory = stand_ins
    secret = 'not-a-real-secret-7f3a'
    connection = connection_class()
    connection.change_user('opus', secret, 'db')
    connection.change_user('opus', passwd=secret)

    by_position, by_keyword = _records(directory)
    assert by_position['kind'] == hook.KIND_WIRE_PREFIX + 'change_user'
    assert by_position['params'] == repr((('opus', hook.PASSWORD_GIVEN, 'db'), {}))
    assert by_keyword['params'] == repr((('opus',), {'passwd': hook.PASSWORD_GIVEN}))
    assert all(secret not in path.read_text() for path in directory.iterdir() if path.is_file())


class _ShortWrites:
    """The `os` module, but for a ``write`` that stores at most a few bytes each time."""

    def __init__(self, most: int) -> None:
        self._most = most

    def write(self, descriptor: int, data: bytes) -> int:
        """Store the first bytes of the data and say how many."""
        return os.write(descriptor, bytes(data[: self._most]))

    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)


def test_a_record_written_in_pieces_is_written_whole(
    stand_ins: tuple[type, type, Path],
    exits: list[Callable[[], None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write that stores part of a record is followed by more until all of it is
    stored: the process's header, each record and its exit line."""
    connection_class, cursor_class, directory = stand_ins
    monkeypatch.setattr(hook, 'os', _ShortWrites(7))
    cursor_class(connection_class()).execute('SELECT %s, %s', (1, 'a'))
    (handler,) = exits
    handler()

    (path,) = directory.glob('*.jsonl')
    header, *_, last = map(json.loads, path.read_text().splitlines())
    (record,) = _records(directory)
    assert header[hook.PROCESS_KEY]['pid'] == os.getpid()
    assert record['sql'] == 'SELECT %s, %s'
    assert last == {hook.EXIT_KEY: {'how': hook.EXIT_ATEXIT, 'code': None}}


def test_a_record_the_file_takes_none_of_fails_the_statement(
    stand_ins: tuple[type, type, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capture missing a record is not a capture of the run, so the call fails loudly."""
    connection_class, cursor_class, _ = stand_ins
    connection = connection_class()
    monkeypatch.setattr(hook, 'os', _ShortWrites(0))

    with pytest.raises(OSError, match='took none'):
        cursor_class(connection).execute('SELECT 1')


def test_a_loaded_file_is_digested_and_kept_once(
    stand_ins: tuple[type, type, Path], tmp_path_factory: pytest.TempPathFactory
) -> None:
    """A load records its file's digest, lines and bytes, read before the statement runs,
    from a parameter or a literal; one content is kept once; a missing file is marked."""
    connection_class, cursor_class, directory = stand_ins
    rows = tmp_path_factory.mktemp('rows') / 'rows.tsv'
    rows.write_bytes(b'1\ta\n2\tb\n')
    cursor = cursor_class(connection_class())
    cursor.execute('LOAD DATA LOCAL INFILE %s INTO TABLE `t` (`id`,`v`)', [str(rows)])
    cursor.execute(f"LOAD DATA LOCAL INFILE '{rows}' INTO TABLE `t` (`id`,`v`)")
    cursor.execute('LOAD DATA LOCAL INFILE %s INTO TABLE `t`', [str(rows) + '.gone'])

    by_parameter, by_literal, missing = (r[hook.INFILE_KEY] for r in _records(directory))
    assert by_parameter == by_literal
    assert by_parameter[hook.INFILE_LINES] == 2
    assert by_parameter[hook.INFILE_BYTES] == len(b'1\ta\n2\tb\n')
    (kept,) = (directory / hook.INFILE_DIRECTORY).iterdir()
    assert kept.name == f'{by_parameter[hook.INFILE_SHA256]}.gz'
    assert gzip.decompress(kept.read_bytes()) == b'1\ta\n2\tb\n'
    assert missing == {hook.INFILE_MISSING: True}


def test_a_process_that_wrote_records_ends_its_file_with_how_it_exited(
    stand_ins: tuple[type, type, Path], exits: list[Callable[[], None]]
) -> None:
    """A file with no exit line is the file of a process that was killed."""
    connection_class, _, directory = stand_ins
    connection_class().commit()

    (handler,) = exits
    handler()

    (path,) = directory.glob('*.jsonl')
    last = json.loads(path.read_text().splitlines()[-1])
    assert last == {hook.EXIT_KEY: {'how': hook.EXIT_ATEXIT, 'code': None}}


def test_the_plugin_records_the_base_temporary_directory_and_the_time_window(
    tmp_path: Path,
) -> None:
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
    assert record[hook.RUN_RECORD_BASETEMP] == [str(basetemp.resolve())]
    clock = record[hook.RUN_RECORD_CLOCK]
    assert clock[hook.CLOCK_START_UTC] <= clock[hook.CLOCK_END_UTC]
    assert clock[hook.CLOCK_START_LOCAL] <= clock[hook.CLOCK_END_LOCAL]
    again = subprocess.run(  # nosec B603 - this interpreter and the test's own file
        command, env=environment, capture_output=True, text=True, check=False
    )
    assert again.returncode != 0
    assert 'already holds a capture' in again.stdout + again.stderr
