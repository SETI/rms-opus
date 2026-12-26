"""Record every statement a process sends to MySQL, to a file, for later comparison.

This module is deliberately standalone -- standard library only, no import of the
repository -- because ``startup/sitecustomize.py`` loads it by file path into every Python
process the suite starts (the import pipeline's subprocesses, ``manage.py migrate``), where
nothing of the repository is on the path yet.

**Where it hooks in.** Every statement MySQLdb sends passes through a method of
``MySQLdb.connections.Connection``, which is the one Python class every connection of every
process is an instance of -- the pipeline's own, Django's, and the suite's -- and which
inherits the driver's C implementation. `install` wraps three layers of that class:

* its constructor, which records the arguments the connection was opened with
  (`KIND_CONNECT`), every password among them replaced by `PASSWORD_GIVEN`;
* the cursor's ``execute`` and ``executemany``, which record the statement as it was
  written -- the text with its ``%s`` placeholders, and the parameters -- once, however
  many ``execute`` calls an ``executemany`` makes inside. A ``LOAD DATA LOCAL INFILE``
  statement also records the file it names, read before the driver sends it (`INFILE_KEY`);
* every method of the connection that puts something on the wire (`WIRE_METHODS`):
  ``query`` and ``send_query``, which every cursor method ends in; the transaction
  controls ``commit``, ``rollback``, ``autocommit`` and ``begin``; ``close``; and the rest
  that send a command, ``change_user``'s password replaced by `PASSWORD_GIVEN` as the
  constructor's is. A wire ``query`` made while a cursor method is recording is the
  same statement and is not written again. One made *outside* a cursor method is
  written, as a ``wire:query`` entry: that is how a statement that bypassed the cursor
  layer would show.

Nothing sends a statement without one of those methods, because the driver's C object has
no other way onto the connection's socket and ``Connection`` is the only class that
exposes it. A statement written to a socket by some other library is not MySQLdb's and is
not the import's; the suite has none.

**What a record is.** A line of JSON in ``<directory>/<pid>-<start>.jsonl``, one file per
process: the running test (``PYTEST_CURRENT_TEST``, which a subprocess inherits at spawn),
the connection's number within the process, the kind of call, the text and the
``repr`` of the parameters. The first line of a file names the process (`PROCESS_KEY`);
the last, when the process ended through Python's exit handlers or ``os._exit``, says so
(`EXIT_KEY`). A process the operating system killed has no such line, and the comparer
reads its last statements as cut short.
"""

from __future__ import annotations

import atexit
import gzip
import hashlib
import itertools
import json
import os
import re
import sys
import threading
import time
from typing import Any, NoReturn

#: The environment variable naming the directory captures are written to. A process with
#: it set and the driver importable records; one without records nothing.
CAPTURE_DIR_ENV_VAR = 'OPUS_SQL_CAPTURE_DIR'

#: The file in the capture directory that describes the run as a whole: a JSON object
#: whose `RUN_RECORD_BASETEMP` lists the pytest process's base temporary directory, as
#: pytest resolved it and, when ``--basetemp`` named it otherwise, as it was named, and
#: whose `RUN_RECORD_CLOCK` holds the run's time window. The plugin writes it; the comparer
#: reads it.
RUN_RECORD_FILE = 'run.json'

#: The key of `RUN_RECORD_FILE` that lists the base temporary directory's spellings.
RUN_RECORD_BASETEMP = 'basetemp'

#: The key of `RUN_RECORD_FILE` that holds the run's time window: an object with the
#: wall-clock time the run started and ended, each as UTC and as local time, naive, in ISO
#: format (`CLOCK_START_UTC`, `CLOCK_END_UTC`, `CLOCK_START_LOCAL`, `CLOCK_END_LOCAL`).
RUN_RECORD_CLOCK = 'clock'
CLOCK_START_UTC = 'start_utc'
CLOCK_END_UTC = 'end_utc'
CLOCK_START_LOCAL = 'start_local'
CLOCK_END_LOCAL = 'end_local'

#: The directory, inside the capture directory, that holds a copy of every distinct file a
#: ``LOAD DATA LOCAL INFILE`` statement read, gzipped and named by the SHA-256 of its bytes.
INFILE_DIRECTORY = 'infiles'

#: The key of a record that describes the file its ``LOAD DATA LOCAL INFILE`` read: an
#: object holding `INFILE_SHA256`, `INFILE_LINES` and `INFILE_BYTES` of the file as it was
#: when the statement was sent, or `INFILE_MISSING` when no such file could be read.
INFILE_KEY = 'infile'
INFILE_SHA256 = 'sha256'
INFILE_LINES = 'lines'
INFILE_BYTES = 'bytes'
INFILE_MISSING = 'missing'

#: The key of a process file's first line, which names the process.
PROCESS_KEY = 'process'

#: The key of a process file's last line when the process ended through Python's exit
#: handlers (`EXIT_ATEXIT`) or through ``os._exit`` (`EXIT_OS_EXIT`).
EXIT_KEY = 'exit'
EXIT_ATEXIT = 'atexit'
EXIT_OS_EXIT = 'os._exit'

#: What pytest keeps the running test's id and phase in.
CURRENT_TEST_ENV_VAR = 'PYTEST_CURRENT_TEST'

#: What a record's test field holds outside a test.
NO_TEST = '-'

#: The kind of a record written by ``execute`` and by ``executemany``.
KIND_EXECUTE = 'execute'
KIND_EXECUTEMANY = 'executemany'

#: The kind of the record a connection's constructor writes.
KIND_CONNECT = 'connect'

#: The prefix of the kind of a record written by a connection method.
KIND_WIRE_PREFIX = 'wire:'

#: The connection methods that put a command on the wire. The ones the installed driver
#: lacks are skipped; `install` returns the ones it wrapped.
WIRE_METHODS = (
    'query',
    'send_query',
    'commit',
    'rollback',
    'autocommit',
    'begin',
    'select_db',
    'set_character_set',
    'set_server_option',
    'change_user',
    'ping',
    'kill',
    'show_warnings',
    'shutdown',
    'stat',
    'dump_debug_info',
    'close',
)

#: The wire methods whose first argument is statement text, which are the ones that
#: matter when they are met outside a cursor method.
_QUERY_METHODS = ('query', 'send_query')

#: The keyword arguments of a connection that carry a password, and the position of the
#: password among MySQLdb's positional arguments (host, user, password, ...). Their value
#: is never written: `PASSWORD_GIVEN` stands for it.
PASSWORD_KEYWORDS = frozenset({'passwd', 'password'})
PASSWORD_POSITION = 2
PASSWORD_GIVEN = '<PASSWORD GIVEN>'

#: The wire methods that take a password, and its position among their positional
#: arguments (``change_user(user, passwd, db)``). Its value is never written, given by
#: position or by a keyword of `PASSWORD_KEYWORDS`.
WIRE_PASSWORD_POSITIONS = {'change_user': 1}

#: A ``LOAD DATA LOCAL INFILE`` statement, and the file name it holds as a literal when it
#: does not take it as its first parameter.
_LOAD_DATA = re.compile(r'\bLOAD\s+DATA\s+LOCAL\s+INFILE\s+', re.IGNORECASE)
_LITERAL_FILE = re.compile(r"\bINFILE\s+'([^']*)'", re.IGNORECASE)

#: The attribute a connection carries its number within the process in.
_CONNECTION_NUMBER_ATTRIBUTE = '_opus_capture_number'


def _write_all(descriptor: int, data: bytes) -> None:
    """Write the whole of some bytes to a file, in as many writes as it takes.

    A write can store less than it was given, as one that reaches a file size limit
    does; the rest is written after it, so a record is never left cut off.

    Parameters:
        descriptor: The open file.
        data: What to write.

    Raises:
        OSError: If a write raises, or stores nothing of what is left.
    """
    left = memoryview(data)
    while left:
        written = os.write(descriptor, left)
        if written <= 0:
            raise OSError(f'A capture file took none of the last {len(left)} bytes of a record')
        left = left[written:]


class _Writer:
    """One process's capture file, opened on first use and reopened after a fork."""

    def __init__(self, directory: str) -> None:
        """Remember where to write; nothing is opened until a record is.

        Parameters:
            directory: The capture directory.
        """
        self._directory = directory
        self._lock = threading.Lock()
        self._descriptor: int | None = None
        self._pid = -1

    def reset_after_fork(self) -> None:
        """Forget the parent's file, so that the child opens one of its own."""
        self._lock = threading.Lock()
        self._descriptor = None
        self._pid = -1

    def write(self, record: dict[str, Any]) -> None:
        """Append one record, opening the process's file first if need be.

        Parameters:
            record: What to write, as a JSON object.
        """
        with self._lock:
            if self._descriptor is None or self._pid != os.getpid():
                self._open()
            assert self._descriptor is not None
            _write_all(self._descriptor, (json.dumps(record) + '\n').encode('utf-8'))

    def write_exit(self, how: str, code: int | None) -> None:
        """Append the process's exit line, if this process has written anything.

        Parameters:
            how: `EXIT_ATEXIT` or `EXIT_OS_EXIT`.
            code: The exit status ``os._exit`` was given, or None.
        """
        with self._lock:
            if self._descriptor is None or self._pid != os.getpid():
                return
            line = json.dumps({EXIT_KEY: {'how': how, 'code': code}}) + '\n'
            _write_all(self._descriptor, line.encode('utf-8'))

    def _open(self) -> None:
        """Open this process's file and write its header line."""
        self._pid = os.getpid()
        name = f'{self._pid}-{time.time_ns()}.jsonl'
        self._descriptor = os.open(
            os.path.join(self._directory, name), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
        )
        header = {PROCESS_KEY: {'pid': self._pid, 'argv': sys.argv}}
        _write_all(self._descriptor, (json.dumps(header) + '\n').encode('utf-8'))


class _State(threading.local):
    """Per-thread: how many cursor methods are recording on this thread."""

    depth = 0


def _current_test() -> str:
    """Return the running test's id and phase, or `NO_TEST`."""
    return os.environ.get(CURRENT_TEST_ENV_VAR, NO_TEST)


def _text(statement: Any) -> str:
    """Return a statement as text, whether the driver was handed text or bytes."""
    if isinstance(statement, (bytes, bytearray)):
        return bytes(statement).decode('utf-8', errors='replace')
    return str(statement)


def stable_repr(value: Any) -> str:
    """Return a ``repr`` of a connection argument that is the same in every run.

    A function or a class is written as its module and qualified name, not with the
    address ``repr`` gives it; a mapping's items are written in sorted order.

    Parameters:
        value: The argument.

    Returns:
        Its text.
    """
    if isinstance(value, dict):
        items = sorted((stable_repr(key), stable_repr(item)) for key, item in value.items())
        return '{' + ', '.join(f'{key}: {item}' for key, item in items) + '}'
    if isinstance(value, (list, tuple)):
        inner = ', '.join(stable_repr(item) for item in value)
        return f'[{inner}]' if isinstance(value, list) else f'({inner})'
    if callable(value):
        module = getattr(value, '__module__', None) or '?'
        name = getattr(value, '__qualname__', None) or type(value).__qualname__
        return f'<{module}.{name}>'
    return repr(value)


def connect_arguments(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    """Return a connection's arguments as a record holds them, with no password in them.

    Parameters:
        args: The positional arguments, in MySQLdb's order.
        kwargs: The keyword arguments.

    Returns:
        The positional arguments and the keyword arguments, in `stable_repr` form; a
        password given either way is `PASSWORD_GIVEN`.
    """
    positional = [
        PASSWORD_GIVEN if index == PASSWORD_POSITION else stable_repr(value)
        for index, value in enumerate(args)
    ]
    keywords = {
        key: PASSWORD_GIVEN if key in PASSWORD_KEYWORDS else stable_repr(value)
        for key, value in sorted(kwargs.items())
    }
    return json.dumps({'args': positional, 'kwargs': keywords}, sort_keys=True)


def wire_arguments(name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    """Return a wire method's arguments as a record holds them, with no password in them.

    Parameters:
        name: The method.
        args: Its positional arguments.
        kwargs: Its keyword arguments.

    Returns:
        The ``repr`` of the two; for a method of `WIRE_PASSWORD_POSITIONS`, a password
        given either way is `PASSWORD_GIVEN`.
    """
    position = WIRE_PASSWORD_POSITIONS.get(name)
    if position is not None:
        args = tuple(PASSWORD_GIVEN if n == position else value for n, value in enumerate(args))
        kwargs = {
            key: PASSWORD_GIVEN if key in PASSWORD_KEYWORDS else value
            for key, value in kwargs.items()
        }
    return repr((args, kwargs))


def _load_data_file(text: str, args: Any) -> str | None:
    """Return the file a ``LOAD DATA LOCAL INFILE`` statement reads, or None if it is not one.

    Parameters:
        text: The statement as written.
        args: Its parameters.

    Returns:
        The file's name: the first parameter when it takes the name as one, else the
        literal the statement holds.
    """
    if _LOAD_DATA.search(text) is None:
        return None
    literal = _LITERAL_FILE.search(text)
    if literal is not None:
        return literal.group(1)
    if isinstance(args, (list, tuple)) and len(args) > 0 and isinstance(args[0], str):
        return args[0]
    return None


def describe_infile(path: str, directory: str) -> dict[str, Any]:
    """Describe the file a load is about to read, and keep a copy of it in the capture.

    Parameters:
        path: The file.
        directory: The capture directory; the copy goes to its `INFILE_DIRECTORY`, once
            for each distinct content.

    Returns:
        The record's `INFILE_KEY` value.
    """
    try:
        with open(path, 'rb') as stream:
            content = stream.read()
    except OSError:
        return {INFILE_MISSING: True}
    digest = hashlib.sha256(content).hexdigest()
    store = os.path.join(directory, INFILE_DIRECTORY)
    os.makedirs(store, exist_ok=True)
    target = os.path.join(store, f'{digest}.gz')
    if not os.path.exists(target):
        partial = f'{target}.{os.getpid()}.{threading.get_ident()}.part'
        with gzip.open(partial, 'wb') as stream:
            stream.write(content)
        os.replace(partial, target)
    return {
        INFILE_SHA256: digest,
        INFILE_LINES: content.count(b'\n'),
        INFILE_BYTES: len(content),
    }


def install(connection_class: Any, cursor_class: Any, directory: str) -> list[str]:
    """Wrap the driver's classes so that every statement is written to a capture file.

    Parameters:
        connection_class: ``MySQLdb.connections.Connection``, or a stand-in with the same
            methods.
        cursor_class: ``MySQLdb.cursors.BaseCursor``, or a stand-in with ``execute`` and
            ``executemany``.
        directory: The capture directory, which must exist.

    Returns:
        The names of the connection methods that were wrapped, in `WIRE_METHODS` order.
    """
    writer = _Writer(directory)
    os.register_at_fork(after_in_child=writer.reset_after_fork)
    atexit.register(writer.write_exit, EXIT_ATEXIT, None)
    original_exit = os._exit

    def recorded_exit(status: int) -> NoReturn:
        writer.write_exit(EXIT_OS_EXIT, status)
        original_exit(status)

    os._exit = recorded_exit
    state = _State()
    numbers = itertools.count(1)

    def number_of(connection: Any) -> int:
        """Return the connection's number, giving it one the first time it is seen."""
        number = connection.__dict__.get(_CONNECTION_NUMBER_ATTRIBUTE)
        if number is None:
            number = next(numbers)
            connection.__dict__[_CONNECTION_NUMBER_ATTRIBUTE] = number
        return int(number)

    def record(
        connection: Any,
        kind: str,
        text: str | None,
        params: str | None,
        infile: dict[str, Any] | None = None,
    ) -> None:
        """Write one record."""
        entry = {
            'test': _current_test(),
            'conn': number_of(connection),
            'kind': kind,
            'sql': text,
            'params': params,
        }
        if infile is not None:
            entry[INFILE_KEY] = infile
        writer.write(entry)

    def wrap_constructor() -> None:
        """Replace the connection's constructor with one that records its arguments."""
        original = connection_class.__init__

        def recorded(self: Any, *args: Any, **kwargs: Any) -> None:
            record(self, KIND_CONNECT, None, connect_arguments(args, kwargs))
            original(self, *args, **kwargs)

        connection_class.__init__ = recorded

    def wrap_cursor(name: str, kind: str) -> None:
        """Replace one cursor method with one that records, then calls the original."""
        original = getattr(cursor_class, name)

        def recorded(self: Any, query: Any, args: Any = None) -> Any:
            if state.depth == 0:
                text = _text(query)
                path = _load_data_file(text, args) if kind == KIND_EXECUTE else None
                infile = None if path is None else describe_infile(path, directory)
                record(self.connection, kind, text, repr(args), infile)
            state.depth += 1
            try:
                return original(self, query, args)
            finally:
                state.depth -= 1

        setattr(cursor_class, name, recorded)

    def wrap_wire(name: str) -> None:
        """Replace one connection method with one that records, then calls the original."""
        original = getattr(connection_class, name)

        def recorded(self: Any, *args: Any, **kwargs: Any) -> Any:
            if name in _QUERY_METHODS:
                if state.depth == 0 and args:
                    record(self, KIND_WIRE_PREFIX + name, _text(args[0]), None)
            else:
                record(self, KIND_WIRE_PREFIX + name, None, wire_arguments(name, args, kwargs))
            return original(self, *args, **kwargs)

        setattr(connection_class, name, recorded)

    wrap_constructor()
    wrap_cursor('execute', KIND_EXECUTE)
    wrap_cursor('executemany', KIND_EXECUTEMANY)
    wrapped = [name for name in WIRE_METHODS if hasattr(connection_class, name)]
    for name in wrapped:
        wrap_wire(name)
    return wrapped


def install_for_driver(directory: str) -> list[str]:
    """Install on the real MySQLdb classes.

    Parameters:
        directory: The capture directory, which must exist.

    Returns:
        The names of the connection methods that were wrapped.
    """
    import MySQLdb.connections
    import MySQLdb.cursors

    return install(MySQLdb.connections.Connection, MySQLdb.cursors.BaseCursor, directory)
