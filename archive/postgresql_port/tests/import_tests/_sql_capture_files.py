"""Captures written by hand, for the tests of the comparer."""

import json
from pathlib import Path

from import_tests.tools.sql_capture import hook

#: The test every hand-written statement belongs to, unless it names another.
TEST = 't::a (call)'

#: One record's fields: test, kind, text, parameters.
Record = tuple[str, str, str | None, str | None]


def write_capture(
    directory: Path,
    *streams: list[Record],
    exited: bool = True,
    clock: dict[str, str] | None = None,
) -> Path:
    """Write a capture of one process, each stream a connection.

    Parameters:
        directory: Where the capture goes.
        streams: The records of each connection.
        exited: Whether the process's file ends in an exit line; a file without one is a
            killed process's.
        clock: The run's time window, as `hook.RUN_RECORD_CLOCK` holds it, or None for a
            capture that recorded none.

    Returns:
        The directory.
    """
    directory.mkdir(parents=True)
    lines = [
        json.dumps({hook.PROCESS_KEY: {'pid': 1, 'argv': ['/anywhere/opus_import/__main__.py']}})
    ]
    for number, stream in enumerate(streams, start=1):
        lines.extend(
            json.dumps({'test': test, 'conn': number, 'kind': kind, 'sql': sql, 'params': params})
            for test, kind, sql, params in stream
        )
    if exited:
        lines.append(json.dumps({hook.EXIT_KEY: {'how': hook.EXIT_ATEXIT, 'code': None}}))
    (directory / '1-1.jsonl').write_text('\n'.join(lines) + '\n')
    if clock is not None:
        (directory / hook.RUN_RECORD_FILE).write_text(json.dumps({hook.RUN_RECORD_CLOCK: clock}))
    return directory


def statement(sql: str, params: str = '()', test: str = TEST) -> Record:
    """Return an ``execute`` record's fields."""
    return (test, hook.KIND_EXECUTE, sql, params)


def wire(name: str, test: str = TEST) -> Record:
    """Return a connection method's record's fields, as the hook writes one with no
    arguments."""
    return (test, hook.KIND_WIRE_PREFIX + name, None, '((), {})')
