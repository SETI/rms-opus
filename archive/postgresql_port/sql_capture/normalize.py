"""What legitimately differs between two captures of one tree, and how it is made equal.

Every normalization here replaces a value the code does not choose: it comes from the
clock, the operating system, the test runner or a Python set. A change to *which*
statement is sent, or to its text or its parameters, is never one of them. None collapses
a value to something that also stands for a different value of the same kind, and the
ones that act on a pattern only act on the table or statement the pattern belongs to.

Three depend on the capture and are built from what it recorded
(`import_tests.tools.sql_capture.hook.RUN_RECORD_FILE`): the run's base temporary
directory (`recorded_basetemp`), the run's time window (`clock_reading`), and the
server-wide lock names its schemas give (`LockNames`). The rest (`NORMALIZERS`) are the
same for every capture.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from import_tests.tools.sql_capture import hook
from opus_import import generations, import_processes
from opus_import.importdb import LOCK_NAME_PREFIX
from opus_import.steps import do_register


@dataclass(frozen=True)
class Normalizer:
    """One thing that legitimately differs between two runs, and how it is made equal.

    Attributes:
        name: What it is, which is also what the summary counts its applications under.
        apply: Takes one record's line and returns it with the varying part replaced, and
            how many parts it replaced.
    """

    name: str
    apply: Callable[[str], tuple[str, int]]


def _replacing(
    name: str,
    pattern: str,
    replacement: str | Callable[[re.Match[str]], str],
    *,
    only_in: str | None = None,
) -> Normalizer:
    """Return a normalizer that replaces every match of a pattern.

    Parameters:
        name: The normalizer's name.
        pattern: The regular expression of what varies.
        replacement: What takes its place, or a function of the match that returns it.
        only_in: A regular expression a line must contain somewhere for the normalizer to
            touch it, or None for every line. It keeps a pattern that is only safe
            beside one table from reaching a value of the same shape elsewhere.

    Returns:
        The normalizer.
    """
    compiled = re.compile(pattern)
    guard = None if only_in is None else re.compile(only_in)

    def apply(line: str) -> tuple[str, int]:
        if guard is not None and guard.search(line) is None:
            return line, 0
        return compiled.subn(replacement, line)

    return Normalizer(name, apply)


#: The key of the list of images in ``obs_preview.preview_images``, what an image is sorted
#: by, and the text a document of them starts with.
VIEWABLES_KEY = 'viewables'
VIEWABLE_SORT_KEY = 'url'
VIEWABLES_OPENING = '{"viewables": '


def _sorted_viewables(line: str) -> tuple[str, int]:
    """Sort the images of every ``{"viewables": [...]}`` document in a line by their URL.

    pdsfile builds the list from a Python set of objects, so two identical imports store
    the same images in a different order; the comparison is about which images an
    observation has. A document that does not round-trip through ``json`` unchanged is
    left alone.

    Parameters:
        line: One record's line.

    Returns:
        The line with each document's list sorted, and how many documents that changed.
    """
    decoder = json.JSONDecoder()
    changed = 0
    position = line.find(VIEWABLES_OPENING)
    while position >= 0:
        try:
            document, end = decoder.raw_decode(line, position)
        except json.JSONDecodeError:
            position = line.find(VIEWABLES_OPENING, position + 1)
            continue
        images = document.get(VIEWABLES_KEY)
        if (
            json.dumps(document) == line[position:end]
            and isinstance(images, list)
            and all(isinstance(image, dict) and VIEWABLE_SORT_KEY in image for image in images)
        ):
            document[VIEWABLES_KEY] = sorted(images, key=lambda image: image[VIEWABLE_SORT_KEY])
            ordered = json.dumps(document)
            if ordered != line[position:end]:
                line = line[:position] + ordered + line[end:]
                changed += 1
        position = line.find(VIEWABLES_OPENING, position + 1)
    return line, changed


#: A session's expiry time, as text or as the ``repr`` of a `datetime.datetime`.
_SESSION_EXPIRY = (
    r'(?<!\d)\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?P<fraction>\.\d+)?(?!\d)'
    r'|datetime\.datetime\(\d+(?:, \d+){4,6}(?P<zone>, tzinfo=(?:[^()]|\([^()]*\))*)?\)'
)


def _session_expiry(match: re.Match[str]) -> str:
    """Return the mark of a session's expiry time, keeping its layout or its time zone."""
    if match.group(0).startswith('datetime.'):
        zone = match.group('zone')
        return f'<SESSION EXPIRY datetime {"naive" if zone is None else zone[2:]}>'
    layout = 'YYYY-MM-DD hh:mm:ss'
    if match.group('fraction'):
        layout += '.' + 'f' * (len(match.group('fraction')) - 1)
    return f'<SESSION EXPIRY {layout}>'


#: The start of a schema's name as the suite names it, which holds the pytest process's
#: id, and what stands for it.
SCHEMA_PID = r'opus_import_test_\d+'
SCHEMA_PID_MARK = 'opus_import_test_<PID>'

#: Every normalization that is the same for every capture, applied in this order after
#: the capture's base temporary directory and before its clock readings.
NORMALIZERS = (
    # The suite names each schema from the pytest process's id.
    _replacing('schema name (pytest process id)', SCHEMA_PID, SCHEMA_PID_MARK),
    # The name `tempfile.mkstemp` gives a bulk load's scratch file: the table's name, then
    # eight characters chosen at random, then the suffix the load asked for.
    _replacing('scratch file name (random part)', r'_[a-z0-9_]{8}\.tsv', '_<RANDOM>.tsv'),
    # The directory pytest makes for a session when no --basetemp names one, which holds
    # the run's scratch files and configuration, for a capture that recorded none.
    _replacing(
        'pytest temporary directory',
        r'/[^\s\'"]*?pytest-of-[^/\s\'"]+/pytest-\d+',
        '<PYTEST_TMP>',
    ),
    # The operating system's id of an importer, which it records when it starts and which
    # its log file's name ends with.
    _replacing(
        'importer process id',
        r"(?<=', )\d+(?=, (?:<CLOCK [^>]*>|datetime\.datetime\([^)]*\)), "
        r"(?:<CLOCK [^>]*>|datetime\.datetime\([^)]*\)), 'running'\])",
        '<OS PID>',
        only_in=r'INSERT INTO `import_process`',
    ),
    _replacing('importer process id in a log file name', r'(?<=_)\d+(?=\.log\b)', '<OS PID>'),
    # A server's id for a connection, which a test passes to KILL, in the statement or as
    # its parameter.
    _replacing('connection id in KILL', r'\bKILL \d+', 'KILL <CONNECTION>'),
    _replacing('connection id given to KILL', r'(?<=\bKILL %s\t\[)\d+(?=\])', '<CONNECTION>'),
    # Django's session key and data, which the test client makes at random.
    _replacing(
        'session key',
        r"'[a-z0-9]{32}'",
        "'<SESSION KEY>'",
        only_in='django_session',
    ),
    _replacing(
        'session data', r"'eyJ[A-Za-z0-9_:.\-]*'", "'<SESSION DATA>'", only_in='django_session'
    ),
    # A session's expiry, which Django and the suite's own sessions set from the clock plus
    # an age, so it falls outside the run's window; only where a session is written, and its
    # layout, or a datetime's zone (naive or which), is kept.
    _replacing(
        'session expiry (the clock plus an age)',
        _SESSION_EXPIRY,
        _session_expiry,
        only_in=r'(INSERT INTO|UPDATE) `?django_session`? ',
    ),
    # The order of the images of an observation's preview, which comes from a Python set.
    Normalizer('preview image order', _sorted_viewables),
)


#: What the run's recorded base temporary directory is replaced with, and what its
#: replacements are counted under.
RECORDED_BASETEMP = '<PYTEST_TMP>'
RECORDED_BASETEMP_NAMING = 'base temporary directory, as the run recorded it'


def recorded_basetemp(directory: Path) -> Normalizer:
    """Return the normalizer that replaces a capture's recorded base temporary directory.

    Parameters:
        directory: A capture directory.

    Returns:
        A normalizer replacing each spelling `hook.RUN_RECORD_FILE` lists, the longest
        first so that one spelling inside another is not half replaced; one that replaces
        nothing when the capture has no record.
    """
    record = run_record(directory)
    spellings = [
        str(spelling) for spelling in cast(list[object], record.get(hook.RUN_RECORD_BASETEMP, []))
    ]
    ordered = sorted(spellings, key=len, reverse=True)

    def apply(line: str) -> tuple[str, int]:
        replaced = 0
        for spelling in ordered:
            replaced += line.count(spelling)
            line = line.replace(spelling, RECORDED_BASETEMP)
        return line, replaced

    return Normalizer(RECORDED_BASETEMP_NAMING, apply)


def run_record(directory: Path) -> dict[str, object]:
    """Return a capture's `hook.RUN_RECORD_FILE`, or an empty record when it has none.

    Parameters:
        directory: A capture directory.

    Returns:
        The record.
    """
    path = directory / hook.RUN_RECORD_FILE
    if not path.exists():
        return {}
    record: dict[str, object] = json.loads(path.read_text(encoding='utf-8'))
    return record


#: What a clock reading's replacements are counted under.
CLOCK_NAMING = 'clock reading during the run (UTC or local, naive or aware, kept)'


@dataclass(frozen=True)
class ClockWindow:
    """When a run happened, in UTC and in local time, to the second.

    Attributes:
        utc: The first and the last second of the run, in UTC.
        local: The same, in the machine's local time.
    """

    utc: tuple[datetime.datetime, datetime.datetime]
    local: tuple[datetime.datetime, datetime.datetime]

    def zone_of(self, value: datetime.datetime) -> str | None:
        """Return ``'UTC'`` or ``'LOCAL'`` when a naive time falls in the run, else None.

        Parameters:
            value: The time, naive.

        Returns:
            Which window holds it; UTC first, when both do.
        """
        if self.utc[0] <= value <= self.utc[1]:
            return 'UTC'
        if self.local[0] <= value <= self.local[1]:
            return 'LOCAL'
        return None


def clock_window(directory: Path) -> ClockWindow | None:
    """Return the time window a capture recorded, or None when it recorded none.

    The start is taken down to its second and the end up to the next one, so a reading
    written to the second is inside when the clock was.

    Parameters:
        directory: A capture directory.

    Returns:
        The window.
    """
    clock = run_record(directory).get(hook.RUN_RECORD_CLOCK)
    if not isinstance(clock, dict):
        return None

    def span(start: str, end: str) -> tuple[datetime.datetime, datetime.datetime]:
        first = datetime.datetime.fromisoformat(clock[start]).replace(microsecond=0)
        last = datetime.datetime.fromisoformat(clock[end]).replace(microsecond=0)
        return first, last + datetime.timedelta(seconds=1)

    return ClockWindow(
        span(hook.CLOCK_START_UTC, hook.CLOCK_END_UTC),
        span(hook.CLOCK_START_LOCAL, hook.CLOCK_END_LOCAL),
    )


#: A ``datetime.datetime`` or ``datetime.date`` as ``repr`` writes it, up to its fields.
_DATETIME_REPR = re.compile(r'datetime\.(datetime|date)\(')

#: A time written as text, ``YYYY-MM-DD HH:MM:SS`` with ``T`` or a space and an optional
#: fraction, or with dashes in the time as a log file's name has it.
_TIME_TEXT = re.compile(
    r'(?<!\d)(\d{4})-(\d\d)-(\d\d)([ T])(\d\d)([:-])(\d\d)\6(\d\d)(\.\d+)?(?!\d)'
)


def _closing_paren(text: str, start: int) -> int:
    """Return the index just past the parenthesis that closes the one before ``start``."""
    depth = 1
    index = start
    while index < len(text) and depth > 0:
        if text[index] == '(':
            depth += 1
        elif text[index] == ')':
            depth -= 1
        index += 1
    return index


def clock_reading(window: ClockWindow | None) -> Normalizer:
    """Return the normalizer that replaces a time when, and only when, it is the clock's.

    A time is the clock's when it falls inside the run's window, read as UTC or as local
    time. It is replaced by a mark that keeps everything the code chose about it: which
    zone it falls in, whether it is a ``datetime`` object or text, for an object whether
    it is naive or carries a time zone and which, and for text its exact layout. A time
    outside the window -- a date in the data, a constant, a time the code moves away from
    the clock -- is compared as it is. Without a window nothing is replaced.

    Parameters:
        window: The capture's window.

    Returns:
        The normalizer.
    """

    def masked_repr(line: str) -> tuple[str, int]:
        out: list[str] = []
        count = 0
        position = 0
        for match in _DATETIME_REPR.finditer(line):
            if match.start() < position:
                continue
            end = _closing_paren(line, match.end())
            inner = line[match.end() : end - 1]
            fields, _, zone = inner.partition(', tzinfo=')
            try:
                numbers = [int(part) for part in fields.split(',')]
            except ValueError:
                continue
            if match.group(1) == 'date':
                if len(numbers) != 3:
                    continue
                day = datetime.date(*numbers)
                if window is None or not any(
                    first.date() <= day <= last.date() for first, last in (window.utc, window.local)
                ):
                    continue
                mark = '<CLOCK date>'
            else:
                if len(numbers) < 3 or len(numbers) > 7:
                    continue
                year, month, day_of, hour, minute, second, micro = (*numbers, 0, 0, 0, 0)[:7]
                reading = datetime.datetime(year, month, day_of, hour, minute, second, micro)
                which = window.zone_of(reading) if window else None
                if which is None:
                    continue
                mark = f'<CLOCK {which} datetime' + (f' tzinfo={zone}>' if zone else ' naive>')
            out.append(line[position : match.start()])
            out.append(mark)
            position = end
            count += 1
        out.append(line[position:])
        return ''.join(out), count

    def masked_text(match: re.Match[str]) -> str | None:
        year, month, day, separator, hour, colon, minute, second, fraction = match.groups()
        value = datetime.datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second)
        )
        which = window.zone_of(value) if window else None
        if which is None:
            return None
        layout = f'YYYY-MM-DD{separator}hh{colon}mm{colon}ss'
        if fraction:
            layout += '.' + 'f' * (len(fraction) - 1)
        return f'<CLOCK {which} text {layout}>'

    def apply(line: str) -> tuple[str, int]:
        if window is None:
            return line, 0
        line, count = masked_repr(line)
        pieces: list[str] = []
        position = 0
        for match in _TIME_TEXT.finditer(line):
            try:
                mark = masked_text(match)
            except ValueError:
                mark = None
            if mark is None:
                continue
            pieces.append(line[position : match.start()])
            pieces.append(mark)
            position = match.end()
            count += 1
        pieces.append(line[position:])
        return ''.join(pieces), count

    return Normalizer(CLOCK_NAMING, apply)


#: A server-wide lock's name, which `opus_import.importdb.lock_name` makes from a hash of
#: the schema's name and what the lock is for.
LOCK_NAME = re.compile(re.escape(LOCK_NAME_PREFIX) + r'[0-9a-f]{40}')

#: The names of a lock found by what it is for, and of one numbered in its connection.
LOCK_RESOLVED_NAMING = 'lock name, named by what it is for'
LOCK_NUMBERED_NAMING = 'lock name, numbered by first use in its connection'

#: What the import's locks are for, as `opus_import.importdb.lock_name` is given them
#: after the schema; an importer's lock also takes the importer's process id, tried up
#: to `IMPORTER_IDS`.
LOCK_PURPOSES: tuple[tuple[str, ...], ...] = (
    (do_register.REGISTRATION_LOCK,),
    (generations.GENERATION_LOCK,),
    (generations.GENERATION_SOLE_WRITER_LOCK,),
)
IMPORTER_IDS = range(1000)

#: The schemas a capture names, as the suite names them, before normalization.
SCHEMA_NAME = re.compile(r'opus_import_test_\d+[A-Za-z0-9_]*')


class LockNames:
    """Replace each lock name with what the lock is for, or with its number in a connection.

    A name made by `opus_import.importdb.lock_name` from one of the capture's schemas and
    one of `LOCK_PURPOSES` (or the importer lock with a process id) is replaced by
    ``opus:<LOCK schema:purpose>``, the schema's process id masked as `SCHEMA_PID_MARK`
    and the rest of its name kept, so a different lock, or the same lock of another
    schema, taken in the same place is a difference.
    A name made from anything else -- a test's own lock -- is replaced by its number in
    order of first use within its connection, so two locks stay two and one lock named
    twice stays one, and what it was made from is not compared.
    """

    def __init__(self, raw_lines: Iterable[str]) -> None:
        """Find every schema the capture names and every lock name they give.

        Parameters:
            raw_lines: Every statement and parameter text of the capture, unnormalized.
        """
        schemas: set[str] = set()
        for line in raw_lines:
            schemas.update(SCHEMA_NAME.findall(line))
        purposes = [*LOCK_PURPOSES]
        purposes.extend((import_processes.IMPORTER_LOCK, str(n)) for n in IMPORTER_IDS)
        self._known: dict[str, str] = {}
        for schema in schemas:
            masked = re.sub(SCHEMA_PID, SCHEMA_PID_MARK, schema)
            for parts in purposes:
                joined = ':'.join([schema, *parts])
                digest = hashlib.sha1(joined.encode('utf-8'), usedforsecurity=False).hexdigest()
                self._known[LOCK_NAME_PREFIX + digest] = ':'.join([masked, *parts])

    def name(self, lines: Sequence[str], applications: Counter[str]) -> tuple[str, ...]:
        """Replace the lock names in one connection's lines.

        Parameters:
            lines: One connection's normalized lines, in order.
            applications: Where to count each replacement.

        Returns:
            The lines with their lock names replaced.
        """
        numbers: dict[str, int] = {}

        def replace(match: re.Match[str]) -> str:
            known = self._known.get(match.group(0))
            if known is not None:
                applications[LOCK_RESOLVED_NAMING] += 1
                return f'{LOCK_NAME_PREFIX}<LOCK {known}>'
            applications[LOCK_NUMBERED_NAMING] += 1
            return (
                f'{LOCK_NAME_PREFIX}<LOCK {numbers.setdefault(match.group(0), len(numbers) + 1)}>'
            )

        return tuple(LOCK_NAME.sub(replace, line) for line in lines)


def normalize(text: str, applications: Counter[str], normalizers: Sequence[Normalizer]) -> str:
    """Apply normalizers in order, counting each one's matches.

    Parameters:
        text: One line.
        applications: Where to count.
        normalizers: What to apply.

    Returns:
        The line normalized.
    """
    for normalizer in normalizers:
        text, count = normalizer.apply(text)
        applications[normalizer.name] += count
    return text


def capture_normalizers(directory: Path) -> tuple[Normalizer, ...]:
    """Return every normalizer for one capture, in the order they apply.

    Parameters:
        directory: The capture directory.

    Returns:
        Its base temporary directory, `NORMALIZERS`, then its clock readings.
    """
    return (recorded_basetemp(directory), *NORMALIZERS, clock_reading(clock_window(directory)))
