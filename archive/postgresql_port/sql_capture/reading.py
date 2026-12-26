"""Read a capture directory back as normalized streams of statements.

A record becomes one line -- its kind, its text with the placeholders, and its parameters
-- and `import_tests.tools.sql_capture.normalize` is applied to it. A
``LOAD DATA LOCAL INFILE`` record's parameters are followed by what the file held
(`infile_mark`): its line count and the SHA-256 of its normalized lines, and the same digest
with the columns that hold mult ids left out, which the comparison of a racing test uses.
Records are grouped by the test that was running and then by *stream*: the statements of
one connection of one process, in the order that connection sent them.
"""

from __future__ import annotations

import functools
import gzip
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from import_tests.tools.sql_capture import hook, normalize
from opus_import import import_util
from opus_import.mult_fields import is_mult_column

#: A ``LOAD DATA`` statement's table, and its column list, the last parenthesized list of
#: its text.
_LOAD_TABLE = re.compile(r'\bINTO TABLE `(\w+)`')
_COLUMN_LIST = re.compile(r'\(((?:`[^`]+`,?)+)\)\s*$')

#: The column a junction table holds its mult ids in, and the suffix of the physical table
#: behind a view, whose columns are the view's.
JUNCTION_MULT_COLUMN = 'mult_id'
PHYSICAL_TABLE_SUFFIX = '_rows'

#: The packaged schemas of the tables that hold observations.
OBSERVATION_SCHEMAS = 'obs_*.json'

#: How a load's file mark starts, and the part of it a racing test's comparison removes:
#: the digest of the whole file, leaving the one taken with its mult id columns emptied.
INFILE_MARK_START = '<INFILE '
WHOLE_DIGEST = re.compile(r' sha256=[0-9a-f]{64}')


class NotACaptureError(ValueError):
    """Raised for a path read as a capture that is not a directory or records no statement."""


@functools.cache
def mult_columns() -> dict[str, frozenset[str]]:
    """Return, for each packaged observation table, the columns that hold mult ids.

    Returns:
        The columns `opus_import.mult_fields.is_mult_column` names, by table.
    """
    found: dict[str, frozenset[str]] = {}
    for path in import_util.table_schema_files(OBSERVATION_SCHEMAS):
        entries = json.loads(path.read_text(encoding='utf-8'))
        columns = frozenset(entry['field_name'] for entry in entries if is_mult_column(entry))
        if columns:
            found[path.name.removesuffix('.json')] = columns
    return found


def load_mult_columns(text: str) -> tuple[tuple[str, ...], frozenset[str]]:
    """Return a ``LOAD DATA`` statement's columns, and those of them that hold mult ids.

    Parameters:
        text: The statement.

    Returns:
        The columns in the file's order, then the ones `mult_columns` names for the
        table (or for the table its name ends `PHYSICAL_TABLE_SUFFIX` on), with a
        junction table's `JUNCTION_MULT_COLUMN`.
    """
    listed = _COLUMN_LIST.search(text)
    columns = tuple(listed.group(1).replace('`', '').split(',')) if listed else ()
    table_match = _LOAD_TABLE.search(text)
    table = '' if table_match is None else table_match.group(1)
    known = mult_columns()
    typed = known.get(table, known.get(table.removesuffix(PHYSICAL_TABLE_SUFFIX), frozenset()))
    return columns, frozenset(c for c in columns if c in typed or c == JUNCTION_MULT_COLUMN)


#: What a file a load read is counted under among the normalizations' applications, and
#: what a record whose file could not be read is marked with.
INFILE_NAMING = 'file read by LOAD DATA, its lines normalized and digested'
INFILE_MISSING_MARK = '<INFILE missing>'


@dataclass(frozen=True)
class Stream:
    """The statements one connection of one process sent while one test ran.

    Attributes:
        process: The process's command line, normalized.
        statements: The normalized lines, in the order they were sent.
        cut_short: Whether the process ended without Python's exit handlers or
            ``os._exit`` -- killed -- so that its last statements may stop anywhere.
    """

    process: str
    statements: tuple[str, ...]
    cut_short: bool = False

    def sort_key(self) -> tuple[str, tuple[str, ...]]:
        """Return what orders streams, so a capture lists them the same way each time."""
        return (self.process, self.statements)


@dataclass
class Capture:
    """One capture directory, read.

    Attributes:
        tests: Each test's streams, in the order `Stream.sort_key` gives.
        applications: How many times each normalization applied.
        has_clock: Whether the capture recorded its time window.
    """

    tests: dict[str, list[Stream]] = field(default_factory=dict)
    applications: Counter[str] = field(default_factory=Counter)
    has_clock: bool = False

    def statement_count(self) -> int:
        """Return how many statements the capture holds."""
        return sum(len(stream.statements) for streams in self.tests.values() for stream in streams)

    def stream_count(self) -> int:
        """Return how many streams the capture holds."""
        return sum(len(streams) for streams in self.tests.values())


def escape(text: str) -> str:
    """Return text on one line: backslash, newline and tab are escaped."""
    return text.replace('\\', '\\\\').replace('\n', '\\n').replace('\t', '\\t')


def _process_name(
    argv: list[str], applications: Counter[str], normalizers: tuple[normalize.Normalizer, ...]
) -> str:
    """Return a process's name: what it ran, without where the checkout is."""
    program = Path(argv[0]).parent.name + '/' + Path(argv[0]).name if argv else '?'
    return normalize.normalize(' '.join([program, *argv[1:]]), applications, normalizers)


class _InfileReader:
    """Digest the files a capture's loads read, each distinct one once."""

    def __init__(
        self,
        directory: Path,
        applications: Counter[str],
        normalizers: tuple[normalize.Normalizer, ...],
    ) -> None:
        """Remember where the files are and how to normalize their lines.

        Parameters:
            directory: The capture directory.
            applications: Where to count the normalizations.
            normalizers: The capture's normalizers.
        """
        self._directory = directory / hook.INFILE_DIRECTORY
        self._applications = applications
        self._normalizers = normalizers
        self._lines: dict[str, list[str]] = {}
        self._marks: dict[tuple[str, tuple[str, ...]], str] = {}

    def _normalized_lines(self, digest: str) -> list[str]:
        """Return one stored file's lines, normalized, reading it the first time."""
        if digest not in self._lines:
            raw = gzip.decompress((self._directory / f'{digest}.gz').read_bytes())
            text = raw.decode('utf-8', errors='replace')
            self._lines[digest] = [
                normalize.normalize(line, self._applications, self._normalizers)
                for line in text.split('\n')
            ]
            self._applications[INFILE_NAMING] += 1
        return self._lines[digest]

    def mark(self, infile: dict[str, Any], text: str) -> str:
        """Return what a load's line carries about its file.

        Parameters:
            infile: The record's `hook.INFILE_KEY`.
            text: The statement, whose column list says which columns hold mult ids.

        Returns:
            ``<INFILE lines=N sha256=X mult-masked=Y>``: N the file's line count, X the
            SHA-256 of its normalized lines, Y the same with every column that holds mult
            ids (`load_mult_columns`) emptied.
        """
        if infile.get(hook.INFILE_MISSING):
            return INFILE_MISSING_MARK
        columns, mult = load_mult_columns(text)
        key = (infile[hook.INFILE_SHA256], columns)
        if key not in self._marks:
            lines = self._normalized_lines(key[0])
            masked_positions = {i for i, c in enumerate(columns) if c in mult}
            whole = hashlib.sha256('\n'.join(lines).encode('utf-8')).hexdigest()
            masked_lines = [
                '\t'.join(
                    '' if i in masked_positions else value
                    for i, value in enumerate(line.split('\t'))
                )
                for line in lines
            ]
            masked = hashlib.sha256('\n'.join(masked_lines).encode('utf-8')).hexdigest()
            self._marks[key] = (
                f'{INFILE_MARK_START}lines={infile[hook.INFILE_LINES]} sha256={whole} '
                f'mult-masked={masked}>'
            )
        return self._marks[key]


def _raw_texts(directory: Path) -> list[str]:
    """Return every statement and parameter text of a capture, unnormalized."""
    texts: list[str] = []
    for path in sorted(directory.glob('*.jsonl')):
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                record = json.loads(line)
                texts.extend(value for value in (record.get('sql'), record.get('params')) if value)
    return texts


def load_capture(directory: Path) -> Capture:
    """Read a capture directory.

    Parameters:
        directory: What `import_tests.tools.sql_capture.plugin` wrote.

    Returns:
        The capture, normalized.

    Raises:
        NotACaptureError: If the path is not a directory, or no file of it records a
            statement, so that a misspelled or empty path is never read as a capture of a
            run that sent nothing.
    """
    if not directory.is_dir():
        raise NotACaptureError(f'{directory} is not a directory')
    capture = Capture(has_clock=normalize.clock_window(directory) is not None)
    normalizers = normalize.capture_normalizers(directory)
    locks = normalize.LockNames(_raw_texts(directory))
    infiles = _InfileReader(directory, capture.applications, normalizers)
    grouped: dict[str, dict[tuple[str, int], list[str]]] = {}
    names: dict[tuple[str, int], str] = {}
    exited: set[str] = set()
    for path in sorted(directory.glob('*.jsonl')):
        process = '?'
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                record = json.loads(line)
                if hook.PROCESS_KEY in record:
                    process = _process_name(
                        record[hook.PROCESS_KEY]['argv'], capture.applications, normalizers
                    )
                    continue
                if hook.EXIT_KEY in record:
                    exited.add(path.name)
                    continue
                key = (path.name, record['conn'])
                test = normalize.normalize(record['test'], capture.applications, normalizers)
                text = f'{record["kind"]}\t{escape(record["sql"] or "")}\t'
                text += escape(record['params'] or '')
                if hook.INFILE_KEY in record:
                    text += ' ' + infiles.mark(record[hook.INFILE_KEY], record['sql'] or '')
                grouped.setdefault(test, {}).setdefault(key, []).append(
                    normalize.normalize(text, capture.applications, normalizers)
                )
                names[key] = process
    if not grouped:
        raise NotACaptureError(f'{directory} holds no capture: no file of it records a statement')
    for test, by_key in grouped.items():
        streams = [
            Stream(
                names[key],
                locks.name(lines, capture.applications),
                cut_short=key[0] not in exited,
            )
            for key, lines in by_key.items()
        ]
        capture.tests[test] = sorted(streams, key=Stream.sort_key)
    return capture
