"""Read two captures, remove what legitimately varies, and name every difference left.

Usage::

    python -m import_tests.tools.sql_capture.compare <capture A> <capture B>

A capture is a directory `import_tests.tools.sql_capture.plugin` wrote. The exit status is
0 when the two are equal and 1 when they differ; the output says how many tests and
statements each held, how often each normalization applied, and for each difference the
test, the process and the statements.

**What is compared.** Every record is reduced to one line -- its kind, its text with the
placeholders, and its parameters -- and `NORMALIZERS` is applied to that line. Records are
grouped by the test that was running and then by *stream*: the statements of one
connection of one process, in the order that connection sent them. The order within a
stream is compared, because it is the order the database saw. The order of the streams of
a test is not, because two processes or two threads of a run race, and which sent first
is not a property of the code: a test's streams are matched as a collection, first those
that are equal, then the rest by how alike they are.

Before `NORMALIZERS`, every spelling of the run's base temporary directory the capture
recorded (`import_tests.tools.sql_capture.hook.RUN_RECORD_FILE`) is replaced wherever it
appears, in a statement, a parameter or a process's command line, so two runs given
different ``--basetemp`` directories compare equal. A capture without that record has
only pytest's default directories replaced, by their shape.

**What is not compared.** Rows the server returned, and the time a statement took. A
capture holds what was sent.
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from import_tests.tools.sql_capture import hook

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

#: How many characters of a statement a difference prints.
SHOWN_CHARS = 600

#: How many characters each side of the first difference between two statements the
#: report shows.
CONTEXT_CHARS = 40

#: How many differences the command prints in full unless told otherwise; the summary line
#: always counts them all.
DEFAULT_SHOWN_DIFFERENCES = 40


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
    replacement: str,
    *,
    only_in: str | None = None,
) -> Normalizer:
    """Return a normalizer that replaces every match of a pattern.

    Parameters:
        name: The normalizer's name.
        pattern: The regular expression of what varies.
        replacement: What takes its place.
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


#: The key of the list of images in ``obs_preview.preview_images``, what an image is sorted
#: by, and the text a document of them starts with.
VIEWABLES_KEY = 'viewables'
VIEWABLE_SORT_KEY = 'url'
VIEWABLES_OPENING = '{"viewables": '

#: Every normalization, applied in this order to each record and to each process's name.
#:
#: Each removes a value that the code does not choose: it comes from the clock, the
#: operating system, the test runner or a Python set. A change to *which* statement is
#: sent, or to its text or its parameters, is never one of them. None collapses a value
#: to something that also stands for a different value of the same kind, and the ones
#: that act on a pattern only act on the table or statement the pattern belongs to.
NORMALIZERS = (
    # The suite names each schema from the pytest process's id.
    _replacing(
        'schema name (pytest process id)', r'opus_import_test_\d+', 'opus_import_test_<PID>'
    ),
    # Wall-clock values a statement carries: a datetime object as a parameter's repr, a
    # timestamp written as text, and the one the pipeline puts in its log file's name.
    _replacing(
        'datetime object',
        r'datetime\.datetime\([0-9, ]+(?:, tzinfo=[^)]*)?\)',
        '<DATETIME>',
    ),
    _replacing('timestamp text', r'\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d+)?', '<TIMESTAMP>'),
    _replacing('log file timestamp', r'\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d', '<LOG TIMESTAMP>'),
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
        r"(?<=', )\d+(?=, <DATETIME>, <DATETIME>, 'running'\])",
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
    path = directory / hook.RUN_RECORD_FILE
    spellings: list[str] = []
    if path.exists():
        spellings = json.loads(path.read_text(encoding='utf-8'))[hook.RUN_RECORD_BASETEMP]
    ordered = sorted(spellings, key=len, reverse=True)

    def apply(line: str) -> tuple[str, int]:
        replaced = 0
        for spelling in ordered:
            replaced += line.count(spelling)
            line = line.replace(spelling, RECORDED_BASETEMP)
        return line, replaced

    return Normalizer(RECORDED_BASETEMP_NAMING, apply)


#: A server-wide lock's name, which `opus_import.importdb.lock_name` makes from a hash of
#: the schema's name and what the lock is for, and so differs between two runs, whose
#: schemas are named for their process ids.
_LOCK_NAME = re.compile(r'opus:[0-9a-f]{40}')

#: What a stream's applications of `_LOCK_NAME` are counted under.
LOCK_NAMING = 'lock name, numbered by first use in its connection'


@dataclass(frozen=True)
class Stream:
    """The statements one connection of one process sent while one test ran.

    Attributes:
        process: The process's command line, normalized.
        statements: The normalized lines, in the order they were sent.
    """

    process: str
    statements: tuple[str, ...]

    def sort_key(self) -> tuple[str, tuple[str, ...]]:
        """Return what orders streams, so a capture lists them the same way each time."""
        return (self.process, self.statements)


#: The tests whose statements the operating system's scheduling decides, as two captures of
#: one tree show: several importer processes race for the bundles of one schema, so which
#: process imports which bundle, which ids it hands out, and how many times a waiting
#: process or the test itself polls the database before what it waits for has happened,
#: differ from run to run; or two threads of one test each take a row lock the other then
#: asks for, and which thread's second statement reaches the server first, and so which
#: one the server picks as the deadlock's victim, is the scheduler's. They are compared by
#: which distinct statement texts were sent,
#: not by connection, order, parameters or number of times, and a capture that stopped
#: short of the other's last statements is not a difference. Each is named as the test's id
#: without its phase and parameters. Every other test is compared statement by statement.
TIMING_DEPENDENT_TESTS = frozenset(
    {
        'import_tests/test_concurrent_import.py::test_every_invocation_succeeds_and_logs_no_error',
        'import_tests/test_coordinator.py::test_a_killed_importer_frees_its_lock_and_its_bundle_is_imported_again',
        'import_tests/test_coordinator.py::test_two_interrupts_abort_and_a_rerun_resumes_to_the_same_result',
        'import_tests/test_coordinator.py::test_a_recovery_deletes_rows_in_tables_created_after_it_connected',
        'import_tests/test_coordinator.py::test_a_bundle_lost_twice_fails_and_nothing_is_finalized',
        'import_tests/test_coordinator.py::test_an_importer_whose_lock_connection_is_killed_aborts_its_bundle',
        'import_tests/test_coordinator.py::test_no_reader_sees_an_importer_before_it_holds_its_lock',
        'import_tests/test_generations.py::test_the_closing_invocations_write_the_pending_generation_alone',
        'import_tests/test_generations.py::test_a_writer_of_the_served_rows_holds_a_begin_off',
        'import_tests/test_generations.py::test_a_lost_queue_importer_in_a_pending_generation_keeps_the_served_rows',
        'import_tests/test_concurrent_import.py::test_an_importer_that_finds_nothing_waits_for_a_registration_in_progress',
        'import_tests/test_session_layer.py::test_a_deadlock_is_retryable',
    }
)


def is_timing_dependent(test: str) -> bool:
    """Return whether a test is one of `TIMING_DEPENDENT_TESTS`, in whatever phase.

    Parameters:
        test: A test's id with its phase, as a capture holds it.

    Returns:
        True if it is compared by statement text alone.
    """
    return test.rsplit(' (', 1)[0] in TIMING_DEPENDENT_TESTS


@dataclass
class Capture:
    """One capture directory, read.

    Attributes:
        tests: Each test's streams, in the order `Stream.sort_key` gives.
        applications: How many times each normalization applied.
    """

    tests: dict[str, list[Stream]] = field(default_factory=dict)
    applications: Counter[str] = field(default_factory=Counter)

    def statement_count(self) -> int:
        """Return how many statements the capture holds."""
        return sum(len(stream.statements) for streams in self.tests.values() for stream in streams)

    def stream_count(self) -> int:
        """Return how many streams the capture holds."""
        return sum(len(streams) for streams in self.tests.values())


@dataclass(frozen=True)
class Difference:
    """One place two captures disagree.

    Attributes:
        test: The test that was running.
        process: The process's command line, or what stands for it.
        only_a: The lines the first capture has there and the second does not.
        only_b: The lines the second has and the first does not.
        note: A sentence saying what kind of difference it is.
    """

    test: str
    process: str
    only_a: tuple[str, ...]
    only_b: tuple[str, ...]
    note: str


def _escape(text: str) -> str:
    """Return text on one line: backslash, newline and tab are escaped."""
    return text.replace('\\', '\\\\').replace('\n', '\\n').replace('\t', '\\t')


def _normalize(
    text: str, applications: Counter[str], normalizers: Sequence[Normalizer] = NORMALIZERS
) -> str:
    """Apply normalizers in order, `NORMALIZERS` by default, counting each one's matches."""
    for normalizer in normalizers:
        text, count = normalizer.apply(text)
        applications[normalizer.name] += count
    return text


def _process_name(
    argv: Sequence[str], applications: Counter[str], normalizers: Sequence[Normalizer]
) -> str:
    """Return a process's name: what it ran, without where the checkout is."""
    program = Path(argv[0]).parent.name + '/' + Path(argv[0]).name if argv else '?'
    return _normalize(' '.join([program, *argv[1:]]), applications, normalizers)


def _number_locks(lines: Sequence[str], applications: Counter[str]) -> tuple[str, ...]:
    """Replace each lock name in one connection's lines with its number in that connection.

    The names are numbered in the order they first appear, so two locks stay two and one
    lock named twice stays one; what a name was made from is not compared.

    Parameters:
        lines: One connection's normalized lines, in order.
        applications: Where to count each replacement.

    Returns:
        The lines with their lock names replaced.
    """
    numbers: dict[str, int] = {}

    def number(match: re.Match[str]) -> str:
        applications[LOCK_NAMING] += 1
        return f'opus:<LOCK {numbers.setdefault(match.group(0), len(numbers) + 1)}>'

    return tuple(_LOCK_NAME.sub(number, line) for line in lines)


def load_capture(directory: Path) -> Capture:
    """Read a capture directory.

    Parameters:
        directory: What `import_tests.tools.sql_capture.plugin` wrote.

    Returns:
        The capture, normalized.
    """
    capture = Capture()
    normalizers = (recorded_basetemp(directory), *NORMALIZERS)
    grouped: dict[str, dict[tuple[str, int], list[str]]] = {}
    names: dict[str, dict[tuple[str, int], str]] = {}
    for path in sorted(directory.glob('*.jsonl')):
        process = '?'
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                record = json.loads(line)
                if 'process' in record:
                    process = _process_name(
                        record['process']['argv'], capture.applications, normalizers
                    )
                    continue
                key = (path.name, record['conn'])
                test = _normalize(record['test'], capture.applications, normalizers)
                text = f'{record["kind"]}\t{_escape(record["sql"] or "")}\t'
                text += _escape(record['params'] or '')
                grouped.setdefault(test, {}).setdefault(key, []).append(
                    _normalize(text, capture.applications, normalizers)
                )
                names.setdefault(test, {})[key] = process
    for test, by_key in grouped.items():
        streams = [
            Stream(names[test][key], _number_locks(lines, capture.applications))
            for key, lines in by_key.items()
        ]
        capture.tests[test] = sorted(streams, key=Stream.sort_key)
    return capture


def _pair_leftovers(
    left: list[Stream], right: list[Stream]
) -> tuple[list[tuple[Stream, Stream]], list[Stream], list[Stream]]:
    """Pair the streams that have no equal one, most alike first.

    Parameters:
        left: The first capture's unmatched streams of one test.
        right: The second's.

    Returns:
        The pairs, then the left streams and the right streams that found no partner.
    """
    candidates = sorted(
        (
            (
                difflib.SequenceMatcher(
                    a=a.statements, b=b.statements, autojunk=False
                ).quick_ratio(),
                i,
                j,
            )
            for i, a in enumerate(left)
            for j, b in enumerate(right)
            if a.process == b.process
        ),
        key=lambda item: (-item[0], item[1], item[2]),
    )
    used_left: set[int] = set()
    used_right: set[int] = set()
    pairs: list[tuple[Stream, Stream]] = []
    for _, i, j in candidates:
        if i not in used_left and j not in used_right:
            used_left.add(i)
            used_right.add(j)
            pairs.append((left[i], right[j]))
    return (
        pairs,
        [stream for i, stream in enumerate(left) if i not in used_left],
        [stream for j, stream in enumerate(right) if j not in used_right],
    )


def _diff_streams(test: str, a: Stream, b: Stream) -> list[Difference]:
    """Return the differences between two streams that were matched."""
    found = []
    matcher = difflib.SequenceMatcher(a=a.statements, b=b.statements, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != 'equal':
            found.append(
                Difference(
                    test,
                    a.process,
                    a.statements[i1:i2],
                    b.statements[j1:j2],
                    f'statements {i1 + 1}-{i2} of the stream differ'
                    if i2 > i1
                    else f'statements are added after statement {i1}',
                )
            )
    return found


def _statement_texts(streams: Sequence[Stream]) -> dict[tuple[str, str], str]:
    """Return each distinct statement text in some streams, with one line that sent it.

    Parameters:
        streams: One test's streams.

    Returns:
        The line of the first use of each (kind, text), keyed by that pair.
    """
    texts: dict[tuple[str, str], str] = {}
    for stream in streams:
        for line in stream.statements:
            kind, text, _ = line.split('\t', 2)
            texts.setdefault((kind, text), line)
    return texts


def _compare_texts(test: str, left: Sequence[Stream], right: Sequence[Stream]) -> list[Difference]:
    """Compare two captures of one timing-dependent test by the statement texts sent.

    How far a process got, and how often something polled, are timing, so one capture may
    hold texts the other stopped short of. What is a difference is each capture sending a
    text the other did not: neither is then the further-along run of the same statements.

    Parameters:
        test: The test's id.
        left: Its streams in the first capture.
        right: Its streams in the second.

    Returns:
        The texts only each capture sent, as one difference, or nothing if one capture's
        texts are all in the other's.
    """
    one, two = _statement_texts(left), _statement_texts(right)
    only_one = [line for key, line in one.items() if key not in two]
    only_two = [line for key, line in two.items() if key not in one]
    if not only_one or not only_two:
        return []
    note = 'compared by distinct statement text only: this test is timing dependent'
    return [Difference(test, '', tuple(only_one), tuple(only_two), note)]


def compare(first: Capture, second: Capture) -> list[Difference]:
    """Return every difference between two captures.

    Parameters:
        first: The capture taken before.
        second: The capture taken after.

    Returns:
        The differences, in test order; empty when the captures are equal.
    """
    found: list[Difference] = []
    for test in [*first.tests, *(t for t in second.tests if t not in first.tests)]:
        left = list(first.tests.get(test, []))
        right = list(second.tests.get(test, []))
        if test not in second.tests:
            found.append(Difference(test, '', (), (), 'the test is only in the first capture'))
            continue
        if test not in first.tests:
            found.append(Difference(test, '', (), (), 'the test is only in the second capture'))
            continue
        if is_timing_dependent(test):
            found.extend(_compare_texts(test, left, right))
            continue
        for stream in list(left):
            if stream in right:
                left.remove(stream)
                right.remove(stream)
        pairs, only_left, only_right = _pair_leftovers(left, right)
        for a, b in pairs:
            found.extend(_diff_streams(test, a, b))
        found.extend(
            Difference(test, s.process, s.statements, (), 'a stream only the first capture has')
            for s in only_left
        )
        found.extend(
            Difference(test, s.process, (), s.statements, 'a stream only the second capture has')
            for s in only_right
        )
    return found


def _show(prefix: str, lines: Sequence[str]) -> str:
    """Return statements as indented, truncated lines under a prefix."""
    return '\n'.join(f'  {prefix} {line[:SHOWN_CHARS]}' for line in lines)


def _where(left: str, right: str) -> str:
    """Return the first place two lines differ, with the text around it on each side."""
    index = next(
        (n for n, (a, b) in enumerate(zip(left, right, strict=False)) if a != b),
        min(len(left), len(right)),
    )
    first, last = max(0, index - CONTEXT_CHARS), index + CONTEXT_CHARS
    return f'first difference at character {index}: {left[first:last]!r} / {right[first:last]!r}'


def report(
    first: Capture,
    second: Capture,
    differences: Sequence[Difference],
    shown: int = DEFAULT_SHOWN_DIFFERENCES,
) -> str:
    """Return the text the command prints.

    Parameters:
        first: The capture taken before.
        second: The capture taken after.
        differences: What `compare` found.
        shown: How many of the differences to print in full.

    Returns:
        A summary, then each difference.
    """
    out = [
        f'A: {len(first.tests)} tests, {first.stream_count()} streams, '
        f'{first.statement_count()} statements',
        f'B: {len(second.tests)} tests, {second.stream_count()} streams, '
        f'{second.statement_count()} statements',
        'normalizations applied (A, B):',
        f'  {RECORDED_BASETEMP_NAMING}: {first.applications[RECORDED_BASETEMP_NAMING]}, '
        f'{second.applications[RECORDED_BASETEMP_NAMING]}',
    ]
    out.extend(
        f'  {n.name}: {first.applications[n.name]}, {second.applications[n.name]}'
        for n in NORMALIZERS
    )
    out.append(
        f'  {LOCK_NAMING}: {first.applications[LOCK_NAMING]}, {second.applications[LOCK_NAMING]}'
    )
    timing = [t for t in first.tests if is_timing_dependent(t)]
    out.append(
        'compared by distinct statement text only (timing dependent): '
        f'{len({t.rsplit(" (", 1)[0] for t in timing})} tests, '
        f'{sum(len(st.statements) for t in timing for st in first.tests[t])} of the first '
        "capture's statements"
    )
    differing = {d.test for d in differences}
    out.append(
        f'{len(differences)} differences in {len(differing)} tests'
        if differences
        else 'the captures are equal'
    )
    for difference in differences[:shown]:
        out.append(f'\n### {difference.test}\n  process: {difference.process}')
        out.append(f'  {difference.note}')
        if difference.only_a:
            out.append(_show('-', difference.only_a))
        if difference.only_b:
            out.append(_show('+', difference.only_b))
        if len(difference.only_a) == len(difference.only_b):
            out.extend(
                f'  {_where(a, b)}'
                for a, b in zip(difference.only_a, difference.only_b, strict=True)
            )
    if len(differences) > shown:
        out.append(f'\n... {len(differences) - shown} more differences not shown')
    return '\n'.join(out)


def main(argv: Sequence[str] | None = None) -> int:
    """Compare two capture directories and print the result.

    Parameters:
        argv: The command line after the program name, or None for ``sys.argv``.

    Returns:
        0 when the captures are equal, 1 when they differ.
    """
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0] if __doc__ else None)
    parser.add_argument('first', type=Path, help='the capture taken before')
    parser.add_argument('second', type=Path, help='the capture taken after')
    parser.add_argument(
        '--shown',
        type=int,
        default=DEFAULT_SHOWN_DIFFERENCES,
        help='how many differences to print in full (default: %(default)s)',
    )
    arguments = parser.parse_args(argv)
    first = load_capture(arguments.first)
    second = load_capture(arguments.second)
    differences = compare(first, second)
    sys.stdout.write(report(first, second, differences, arguments.shown) + '\n')
    return 1 if differences else 0


if __name__ == '__main__':
    sys.exit(main())
