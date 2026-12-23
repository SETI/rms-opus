"""Read two captures, remove what legitimately varies, and name every difference left.

Usage::

    python -m import_tests.tools.sql_capture.compare <capture A> <capture B>

A capture is a directory `import_tests.tools.sql_capture.plugin` wrote. The exit status is
0 when the two are equal, 1 when they differ, and 2, as for any other error of the command
line, when a path is not a directory or holds no record of a statement. The output says
how many tests and statements each held, how often each normalization applied, what each
timing-dependent test left uncompared, and for each difference the test, the process and
the statements.

**What is compared.** `import_tests.tools.sql_capture.reading` turns every record into one
normalized line and groups the lines by test and by *stream*: the statements of one
connection of one process, in order. The order within a stream is compared, because it is
the order the database saw. The order of the streams of a test is not, because two
processes or two threads of a run race, and which sent first is not a property of the
code: a test's streams are matched as a collection, first those that are equal, then in a
polling test each killed process's stream with one it begins, then the rest by how alike
they are. The tests in
`import_tests.tools.sql_capture.timing.TIMING_DEPENDENT_TESTS` are compared as that module
says.

**What is not compared.** Rows the server returned, and the time a statement took. A
capture holds what was sent.
"""

from __future__ import annotations

import argparse
import difflib
import functools
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from import_tests.tools.sql_capture import normalize, reading, timing

#: How many characters of a statement a difference prints.
SHOWN_CHARS = 600

#: How many characters each side of the first difference between two statements the
#: report shows.
CONTEXT_CHARS = 40

#: How many differences the command prints in full unless told otherwise; the summary line
#: always counts them all.
DEFAULT_SHOWN_DIFFERENCES = 40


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


@dataclass
class Comparison:
    """What `compare` found, and what it set aside to find it.

    Attributes:
        differences: Every difference, in test order.
        set_aside: For each thing removed, masked or left uncompared in a timing-dependent
            test, how many there were in the first and in the second capture.
        cut_short: How many streams of a killed process were compared up to where they
            stop, in the first and in the second capture.
    """

    differences: list[Difference] = field(default_factory=list)
    set_aside: dict[str, list[int]] = field(default_factory=dict)
    cut_short: list[int] = field(default_factory=lambda: [0, 0])

    def count(self, side: int, name: str, number: int) -> None:
        """Add to what one side set aside under a name.

        Parameters:
            side: 0 for the first capture, 1 for the second.
            name: What was set aside.
            number: How many.
        """
        self.set_aside.setdefault(name, [0, 0])[side] += number


def _pair_leftovers(
    left: list[reading.Stream], right: list[reading.Stream]
) -> tuple[list[tuple[reading.Stream, reading.Stream]], list[reading.Stream], list[reading.Stream]]:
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
    pairs: list[tuple[reading.Stream, reading.Stream]] = []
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


def _diff_streams(test: str, a: reading.Stream, b: reading.Stream) -> list[Difference]:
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


def _cut_short_agree(a: reading.Stream, b: reading.Stream) -> bool:
    """Return whether two streams differ only in where a killed process stopped."""
    if a.cut_short and timing.is_prefix(a.statements, b.statements):
        return True
    return b.cut_short and timing.is_prefix(b.statements, a.statements)


def _pair_cut_short(
    left: list[reading.Stream], right: list[reading.Stream], comparison: Comparison
) -> tuple[list[reading.Stream], list[reading.Stream]]:
    """Pair each killed process's stream with one of its process it begins, counting them.

    The pairs are a largest matching (`timing.largest_matching`), made before streams are
    paired by how alike they are, so a killed stream is never paired with a stream it
    does not begin while one it does is left to another.

    Parameters:
        left: The first capture's unmatched streams of one test.
        right: The second's.
        comparison: Where to count the pairs, on the side of the killed stream.

    Returns:
        The left streams and the right streams left unpaired.
    """
    begun = timing.largest_matching(
        [
            [j for j, b in enumerate(right) if a.process == b.process and _cut_short_agree(a, b)]
            for a in left
        ]
    )
    for i in begun.values():
        comparison.cut_short[0 if left[i].cut_short else 1] += 1
    paired = set(begun.values())
    return (
        [stream for i, stream in enumerate(left) if i not in paired],
        [stream for j, stream in enumerate(right) if j not in begun],
    )


def _compare_streams(
    test: str,
    left: list[reading.Stream],
    right: list[reading.Stream],
    comparison: Comparison,
    *,
    allow_cut_short: bool,
) -> None:
    """Compare two captures' streams of one test statement by statement.

    Parameters:
        test: The test.
        left: Its streams in the first capture.
        right: Its streams in the second.
        comparison: Where to add what is found.
        allow_cut_short: Whether a killed process's stream need only begin its partner.
    """
    left, right = list(left), list(right)
    for stream in list(left):
        if stream in right:
            left.remove(stream)
            right.remove(stream)
    if allow_cut_short:
        left, right = _pair_cut_short(left, right, comparison)
    pairs, only_left, only_right = _pair_leftovers(left, right)
    for a, b in pairs:
        comparison.differences.extend(_diff_streams(test, a, b))
    comparison.differences.extend(
        Difference(test, s.process, s.statements, (), 'a stream only the first capture has')
        for s in only_left
    )
    comparison.differences.extend(
        Difference(test, s.process, (), s.statements, 'a stream only the second capture has')
        for s in only_right
    )


def _without_polls(
    streams: Sequence[reading.Stream], comparison: Comparison, side: int
) -> list[reading.Stream]:
    """Return a polling test's streams without their polls, counting what was removed."""
    removed: dict[str, int] = {}
    kept = []
    for stream in streams:
        counter = Counter[str]()
        left = timing.remove_polls(stream, counter)
        for name, number in counter.items():
            removed[name] = removed.get(name, 0) + number
        if left is not None:
            kept.append(left)
    for name, number in removed.items():
        comparison.count(side, name, number)
    return kept


def _compare_racing(
    test: str,
    left: Sequence[reading.Stream],
    right: Sequence[reading.Stream],
    comparison: Comparison,
) -> None:
    """Compare a racing test in the bounded form `timing` describes."""
    sides = [
        timing.racing_side(streams, functools.partial(comparison.count, side))
        for side, streams in enumerate((left, right))
    ]
    comparison.differences.extend(
        Difference(test, '', found.only_a, found.only_b, f'racing test: {found.note}')
        for found in timing.compare_racing(*sides)
    )


def compare(first: reading.Capture, second: reading.Capture) -> Comparison:
    """Compare two captures.

    Parameters:
        first: The capture taken before.
        second: The capture taken after.

    Returns:
        The differences, in test order (none when the captures are equal), and what the
        timing-dependent tests set aside.
    """
    comparison = Comparison()
    for test in [*first.tests, *(t for t in second.tests if t not in first.tests)]:
        if test not in second.tests:
            comparison.differences.append(
                Difference(test, '', (), (), 'the test is only in the first capture')
            )
            continue
        if test not in first.tests:
            comparison.differences.append(
                Difference(test, '', (), (), 'the test is only in the second capture')
            )
            continue
        left, right = first.tests[test], second.tests[test]
        name = timing.test_name(test)
        if name in timing.RACING_TESTS:
            _compare_racing(test, left, right, comparison)
        elif name in timing.POLLING_TESTS:
            _compare_streams(
                test,
                _without_polls(left, comparison, 0),
                _without_polls(right, comparison, 1),
                comparison,
                allow_cut_short=True,
            )
        else:
            _compare_streams(test, list(left), list(right), comparison, allow_cut_short=False)
    return comparison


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


#: Every name a capture counts normalizations under, in the order the report lists them.
NORMALIZATION_NAMES = (
    normalize.RECORDED_BASETEMP_NAMING,
    *(n.name for n in normalize.NORMALIZERS),
    normalize.CLOCK_NAMING,
    reading.INFILE_NAMING,
    normalize.LOCK_RESOLVED_NAMING,
    normalize.LOCK_NUMBERED_NAMING,
)


def _timing_lines(first: reading.Capture, comparison: Comparison) -> list[str]:
    """Return the report's account of the timing-dependent tests."""
    out = ['timing-dependent tests:']
    for label, tests in (('polling', timing.POLLING_TESTS), ('racing', timing.RACING_TESTS)):
        held = sorted({timing.test_name(t) for t in first.tests} & tests)
        statements = sum(
            len(s.statements)
            for t, streams in first.tests.items()
            if timing.test_name(t) in tests
            for s in streams
        )
        out.append(f"  {label}: {len(held)} tests, {statements} of the first capture's statements")
        out.extend(f'    {name}' for name in held)
    out.append('  removed, masked or not compared there (A, B):')
    polls = [p.name for p in timing.POLLS] + [timing.POLL_CONNECTION_NAMING]
    races = [
        *(r.name for r in timing.RACE_COLUMNS),
        timing.MULT_FILE_NAMING,
        *(name for name, _ in timing.RACE_PARAMETERS),
        *(name for name, _ in timing.OPTIONAL_UNITS),
        *(name for name, _ in timing.VICTIM_UNITS),
    ]
    groups: tuple[tuple[str, list[str]], ...] = (('poll removed', polls), ('race', races))
    for kind, names in groups:
        for name in names:
            a, b = comparison.set_aside.get(name, [0, 0])
            out.append(f'    {kind}: {name}: {a}, {b}')
    a, b = comparison.cut_short
    out.append(f'    killed process compared up to where it stopped (streams): {a}, {b}')
    out.append(
        '  racing tests do not compare: the order of units within a stream, how many times a '
        'statement or unit was sent, the masked values, the parameters listed above, which '
        'unit of a deadlocked pair was rolled back'
    )
    return out


def report(
    first: reading.Capture,
    second: reading.Capture,
    comparison: Comparison,
    shown: int = DEFAULT_SHOWN_DIFFERENCES,
) -> str:
    """Return the text the command prints.

    Parameters:
        first: The capture taken before.
        second: The capture taken after.
        comparison: What `compare` found.
        shown: How many of the differences to print in full.

    Returns:
        A summary, then each difference.
    """
    out = [
        f'A: {len(first.tests)} tests, {first.stream_count()} streams, '
        f'{first.statement_count()} statements, time window '
        f'{"recorded" if first.has_clock else "not recorded: no time masked"}',
        f'B: {len(second.tests)} tests, {second.stream_count()} streams, '
        f'{second.statement_count()} statements, time window '
        f'{"recorded" if second.has_clock else "not recorded: no time masked"}',
        'normalizations applied (A, B):',
    ]
    out.extend(
        f'  {name}: {first.applications[name]}, {second.applications[name]}'
        for name in NORMALIZATION_NAMES
    )
    out.extend(_timing_lines(first, comparison))
    differences = comparison.differences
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

    Raises:
        SystemExit: With status 2, through the parser, when a path is not a capture
            (`reading.NotACaptureError`).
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
    try:
        first = reading.load_capture(arguments.first)
        second = reading.load_capture(arguments.second)
    except reading.NotACaptureError as error:
        parser.error(str(error))
    comparison = compare(first, second)
    sys.stdout.write(report(first, second, comparison, arguments.shown) + '\n')
    return 1 if comparison.differences else 0


if __name__ == '__main__':
    sys.exit(main())
