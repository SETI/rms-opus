"""Record every statement a process sends to MySQL, to a file, for later comparison.

This module is deliberately standalone -- standard library only, no import of the
repository -- because ``startup/sitecustomize.py`` loads it by file path into every Python
process the suite starts (the import pipeline's subprocesses, ``manage.py migrate``), where
nothing of the repository is on the path yet.

**Where it hooks in.** Every statement MySQLdb sends passes through a method of
``MySQLdb.connections.Connection``, which is the one Python class every connection of every
process is an instance of -- the pipeline's own, Django's, and the suite's -- and which
inherits the driver's C implementation. `install` wraps two layers of that class:

* the cursor's ``execute`` and ``executemany``, which record the statement as it was
  written -- the text with its ``%s`` placeholders, and the parameters -- once, however
  many ``execute`` calls an ``executemany`` makes inside;
* every method of the connection that puts something on the wire (`WIRE_METHODS`):
  ``query`` and ``send_query``, which every cursor method ends in; the transaction
  controls ``commit``, ``rollback``, ``autocommit`` and ``begin``; and the rest that send
  a command. A wire ``query`` made while a cursor method is recording is the same
  statement and is not written again. One made *outside* a cursor method is written, as a
  ``wire:query`` entry: that is how a statement that bypassed the cursor layer would
  show.

Nothing sends a statement without one of those methods, because the driver's C object has
no other way onto the connection's socket and ``Connection`` is the only class that
exposes it. A statement written to a socket by some other library is not MySQLdb's and is
not the import's; the suite has none.

**What a record is.** A line of JSON in ``<directory>/<pid>-<start>.jsonl``, one file per
process: the running test (``PYTEST_CURRENT_TEST``, which a subprocess inherits at spawn),
the connection's number within the process, the kind of call, the text and the
``repr`` of the parameters. The first line of a file names the process.
"""

from __future__ import annotations

import itertools
import json
import os
import sys
import threading
import time
from typing import Any

#: The environment variable naming the directory captures are written to. A process with
#: it set and the driver importable records; one without records nothing.
CAPTURE_DIR_ENV_VAR = 'OPUS_SQL_CAPTURE_DIR'

#: The file in the capture directory that describes the run as a whole: a JSON object
#: whose ``basetemp`` lists the pytest process's base temporary directory, as pytest
#: resolved it and, when ``--basetemp`` named it otherwise, as it was named. The plugin
#: writes it; the comparer reads it.
RUN_RECORD_FILE = 'run.json'

#: The key of `RUN_RECORD_FILE` that lists the base temporary directory's spellings.
RUN_RECORD_BASETEMP = 'basetemp'

#: What pytest keeps the running test's id and phase in.
CURRENT_TEST_ENV_VAR = 'PYTEST_CURRENT_TEST'

#: What a record's test field holds outside a test.
NO_TEST = '-'

#: The kind of a record written by ``execute`` and by ``executemany``.
KIND_EXECUTE = 'execute'
KIND_EXECUTEMANY = 'executemany'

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
)

#: The wire methods whose first argument is statement text, which are the ones that
#: matter when they are met outside a cursor method.
_QUERY_METHODS = ('query', 'send_query')

#: The attribute a connection carries its number within the process in.
_CONNECTION_NUMBER_ATTRIBUTE = '_opus_capture_number'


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
            os.write(self._descriptor, (json.dumps(record) + '\n').encode('utf-8'))

    def _open(self) -> None:
        """Open this process's file and write its header line."""
        self._pid = os.getpid()
        name = f'{self._pid}-{time.time_ns()}.jsonl'
        self._descriptor = os.open(
            os.path.join(self._directory, name), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
        )
        header = {'process': {'pid': self._pid, 'argv': sys.argv}}
        os.write(self._descriptor, (json.dumps(header) + '\n').encode('utf-8'))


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
    state = _State()
    numbers = itertools.count(1)

    def number_of(connection: Any) -> int:
        """Return the connection's number, giving it one the first time it is seen."""
        number = connection.__dict__.get(_CONNECTION_NUMBER_ATTRIBUTE)
        if number is None:
            number = next(numbers)
            connection.__dict__[_CONNECTION_NUMBER_ATTRIBUTE] = number
        return int(number)

    def record(connection: Any, kind: str, text: str | None, params: str | None) -> None:
        """Write one record."""
        writer.write(
            {
                'test': _current_test(),
                'conn': number_of(connection),
                'kind': kind,
                'sql': text,
                'params': params,
            }
        )

    def wrap_cursor(name: str, kind: str) -> None:
        """Replace one cursor method with one that records, then calls the original."""
        original = getattr(cursor_class, name)

        def recorded(self: Any, query: Any, args: Any = None) -> Any:
            if state.depth == 0:
                record(self.connection, kind, _text(query), repr(args))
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
                record(self, KIND_WIRE_PREFIX + name, None, repr((args, kwargs)))
            return original(self, *args, **kwargs)

        setattr(connection_class, name, recorded)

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
