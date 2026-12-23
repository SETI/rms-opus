"""The statement capture's comparer: the tests whose statements the scheduler decides.

A polling test is compared statement by statement once its polls are removed; a racing
test in the bounded form `import_tests.tools.sql_capture.timing` describes. Each case
here is a change the comparison must report, or a run-to-run variation it must not.
"""

from pathlib import Path

import pytest

from import_tests.tools.sql_capture import compare, hook, reading, timing

from ._sql_capture_files import Record, statement, wire, write_capture

#: A test of each class, by its id with a phase.
POLLING = f'{sorted(timing.POLLING_TESTS)[0]} (call)'
RACING = f'{sorted(timing.RACING_TESTS)[0]} (call)'

_DELETE = 'DELETE FROM `obs_general` WHERE `volume_id`=%s'
_UPDATE = 'UPDATE `import_bundle` SET `state`=%s WHERE `id`=%s'
_IS_USED = 'SELECT IS_USED_LOCK(%s) = CONNECTION_ID()'


def _base(test: str) -> list[Record]:
    """A stream of two transactions: a delete, then a bundle's state set."""
    return [
        statement(_DELETE, "('X',)", test),
        wire('commit', test),
        statement(_UPDATE, "('done', 3)", test),
        wire('commit', test),
    ]


def _compare(
    tmp_path: Path, first: list[list[Record]], second: list[list[Record]], *, exited: bool = True
) -> compare.Comparison:
    """Write two captures, each stream a connection, and compare them."""
    one = write_capture(tmp_path / 'a', *first, exited=exited)
    two = write_capture(tmp_path / 'b', *second, exited=exited)
    return compare.compare(reading.load_capture(one), reading.load_capture(two))


def _changes(test: str) -> dict[str, list[Record]]:
    """The changes to `_base` each class must report."""
    base = _base(test)
    return {
        'a statement added': [*base, statement('DELETE FROM `user_cart`', '()', test)],
        'a DELETE and its COMMIT dropped': base[2:],
        'the first COMMIT dropped': [base[0], base[2], base[3]],
        'a parameter changed': [statement(_DELETE, "('Y',)", test), *base[1:]],
        'an UPDATE moved before the first commit': [base[0], base[2], base[1], base[3]],
    }


@pytest.mark.parametrize('test', [POLLING, RACING], ids=['polling', 'racing'])
@pytest.mark.parametrize(
    'change',
    [
        'a statement added',
        'a DELETE and its COMMIT dropped',
        'the first COMMIT dropped',
        'a parameter changed',
        'an UPDATE moved before the first commit',
    ],
)
def test_a_change_to_a_timing_dependent_test_is_a_difference(
    tmp_path: Path, test: str, change: str
) -> None:
    """Neither class lets an added, dropped, changed or reordered statement through."""
    comparison = _compare(tmp_path, [_base(test)], [_changes(test)[change]])

    assert comparison.differences != []


def test_a_polling_test_removes_its_polls_and_counts_them(tmp_path: Path) -> None:
    """An importer asking whether it still holds its lock, two times or five, is the
    scheduler's; the report names the poll and how many each side removed."""

    def polling(times: int) -> list[Record]:
        polls = [statement(_IS_USED, "['x']", POLLING), wire('commit', POLLING)] * times
        return [*_base(POLLING)[:2], *polls, *_base(POLLING)[2:]]

    one = write_capture(tmp_path / 'a', polling(2))
    two = write_capture(tmp_path / 'b', polling(5))
    first, second = reading.load_capture(one), reading.load_capture(two)

    comparison = compare.compare(first, second)

    assert comparison.differences == []
    name = timing.POLLS[0].name
    assert comparison.set_aside[name] == [2, 5]
    assert f'poll removed: {name}: 2, 5' in compare.report(first, second, comparison)


def test_a_statement_off_the_allow_list_is_compared_however_often_it_is_sent(
    tmp_path: Path,
) -> None:
    """Only the named polls are removed: any other repeat is a difference."""
    repeat = statement('SELECT COUNT(*) FROM `obs_general`', '()', POLLING)

    comparison = _compare(
        tmp_path, [[*_base(POLLING), repeat]], [[*_base(POLLING), repeat, repeat]]
    )

    assert comparison.differences != []


def test_a_connection_opened_only_to_poll_is_removed_whole_and_counted(tmp_path: Path) -> None:
    """The suite's own waiting connections come and go with the timing; one that sent
    anything else stays."""
    poll = timing.POLLS[3].texts[0].split('\t', 1)[1]
    waiting = [
        (POLLING, hook.KIND_CONNECT, None, '{}'),
        wire('autocommit', POLLING),
        statement(poll, "('s', 't')", POLLING),
        wire('close', POLLING),
    ]
    working = [*waiting[:2], statement('SELECT 1', '()', POLLING), *waiting[2:]]

    equal = _compare(tmp_path / 'equal', [_base(POLLING), waiting, waiting], [_base(POLLING)])
    different = _compare(tmp_path / 'different', [_base(POLLING), working], [_base(POLLING)])

    assert equal.differences == []
    assert equal.set_aside[timing.POLL_CONNECTION_NAMING] == [2, 0]
    assert different.differences != []


def test_a_killed_process_in_a_polling_test_is_compared_up_to_where_it_stopped(
    tmp_path: Path,
) -> None:
    """A stream whose process left no exit line need only begin its partner; one that
    sent something its partner did not is still a difference."""
    base = _base(POLLING)

    stopped = _compare(tmp_path / 'stopped', [base[:3]], [base], exited=False)
    diverged = _compare(
        tmp_path / 'diverged',
        [[*base[:2], statement('SELECT 2', '()', POLLING)]],
        [base],
        exited=False,
    )
    finished = _compare(tmp_path / 'finished', [base[:3]], [base])

    assert stopped.differences == []
    assert stopped.cut_short == [1, 0]
    assert diverged.differences != []
    assert finished.differences != []


def test_a_racing_test_compares_units_not_their_order_or_their_process(tmp_path: Path) -> None:
    """Which importer sent which transaction, and in what order, is the race's."""
    base = _base(RACING)
    swapped = [[*base[2:], *base[:2]]]

    assert _compare(tmp_path / 'one', [base], swapped).differences == []
    assert _compare(tmp_path / 'two', [base[:2], base[2:]], swapped).differences == []


def test_a_racing_test_masks_the_values_the_race_chooses(tmp_path: Path) -> None:
    """A mult's id is masked and counted; the value it stands for is compared."""
    insert = 'INSERT INTO `mult` (`id`,`value`) VALUES(%s,%s)'

    def inserting(number: int, value: str) -> list[Record]:
        return [statement(insert, f"({number}, '{value}')", RACING), wire('commit', RACING)]

    same = _compare(tmp_path / 'same', [inserting(4, 'a')], [inserting(9, 'a')])
    other = _compare(tmp_path / 'other', [inserting(4, 'a')], [inserting(4, 'b')])

    assert same.differences == []
    assert same.set_aside['mult id'] == [1, 1]
    assert other.differences != []


def test_a_racing_test_does_not_compare_the_parameters_it_names_and_counts_them(
    tmp_path: Path,
) -> None:
    """Which bundle an importer finished is the race's, so a bundle's state update is
    compared by its text and its place in a transaction only."""
    base = _base(RACING)
    changed = [*base[:2], statement(_UPDATE, "('failed', 3)", RACING), base[3]]

    comparison = _compare(tmp_path, [base], [changed])

    assert comparison.differences == []
    name = 'a bundle claimed or finished: which bundle which importer took'
    assert comparison.set_aside[name] == [1, 1]


def test_a_mult_insert_that_lost_the_race_may_appear_on_one_side(tmp_path: Path) -> None:
    """The losing importer rolls its insert back; the unit is set aside and counted."""
    ((_, texts),) = timing.OPTIONAL_UNITS
    insert_text = texts[0].split('\t', 1)[1]
    winner = [
        statement(insert_text, "('d', 1, 'g', 7, 'l', 0, 'v')", RACING),
        wire('commit', RACING),
    ]
    loser = [
        statement(insert_text, "('d', 1, 'g', 8, 'l', 0, 'v')", RACING),
        wire('rollback', RACING),
    ]

    comparison = _compare(tmp_path, [winner], [[*loser, *winner]])

    assert comparison.differences == []
    assert comparison.set_aside[timing.OPTIONAL_UNITS[0][0]] == [0, 1]


def _recovery_check(*work: Record) -> list[Record]:
    """A coordinator's recovery connection, opened as the import opens one, that locks a
    bundle's row and commits, with any further work before it closes."""
    opening = [
        (POLLING, hook.KIND_CONNECT, None, '{}'),
        wire('set_character_set', POLLING),
        wire('autocommit', POLLING),
        statement('USE `opus_import_test_1_co`', 'None', POLLING),
        wire('commit', POLLING),
        statement('SELECT VERSION()', 'None', POLLING),
        wire('commit', POLLING),
    ]
    poll = next(
        p for p in timing.POLLS if p.name == "coordinator finds a bundle's importer not lost"
    )
    timeout, read = (text.split('\t', 1)[1] for text in poll.texts[:2])
    check = [statement(timeout, '[31536000]', POLLING), statement(read, '[1]', POLLING)]
    return [*opening, *check, wire('commit', POLLING), *work, wire('close', POLLING)]


def test_a_coordinators_recovery_check_that_finds_nothing_lost_is_a_poll(tmp_path: Path) -> None:
    """A recovery pass that finds its importer not lost comes and goes with the timing; one
    that goes on to write stays."""
    writing = _recovery_check(
        statement(_UPDATE, "('pending', 1)", POLLING), wire('commit', POLLING)
    )

    equal = _compare(
        tmp_path / 'equal', [_base(POLLING), _recovery_check(), _recovery_check()], [_base(POLLING)]
    )
    different = _compare(tmp_path / 'different', [_base(POLLING), writing], [_base(POLLING)])

    assert equal.differences == []
    assert equal.set_aside[timing.POLL_CONNECTION_NAMING] == [2, 0]
    assert equal.set_aside["coordinator finds a bundle's importer not lost"] == [2, 0]
    assert different.differences != []


def _deadlocked(first_ends: str, second_ends: str) -> list[list[Record]]:
    """The two transactions of a deadlock, each on its own connection, with their endings."""
    ((_, bodies),) = timing.VICTIM_UNITS
    return [
        [
            *(statement(text.split('\t', 1)[1], 'None', RACING) for text in body),
            wire(ending, RACING),
        ]
        for body, ending in zip(bodies, (first_ends, second_ends), strict=True)
    ]


def test_which_transaction_of_a_deadlock_is_rolled_back_is_not_compared(tmp_path: Path) -> None:
    """The server picks the deadlock's victim; that one of the two commits and the other
    rolls back is still compared."""
    swapped = _compare(
        tmp_path / 'swapped',
        _deadlocked('commit', 'rollback'),
        _deadlocked('rollback', 'commit'),
    )
    both_committed = _compare(
        tmp_path / 'both',
        _deadlocked('commit', 'rollback'),
        _deadlocked('commit', 'commit'),
    )

    assert swapped.differences == []
    assert swapped.set_aside[timing.VICTIM_UNITS[0][0]] == [2, 2]
    assert both_committed.differences != []


def test_a_killed_process_in_a_racing_test_need_only_begin_a_unit(tmp_path: Path) -> None:
    """The unfinished last transaction of a killed importer is matched against the other
    side's units; one that no unit begins with is a difference."""
    base = _base(RACING)

    stopped = _compare(tmp_path / 'stopped', [[*base[:2], base[2]]], [base], exited=False)
    diverged = _compare(
        tmp_path / 'diverged',
        [[*base[:2], statement('SELECT 2', '()', RACING)]],
        [base],
        exited=False,
    )

    assert stopped.differences == []
    assert diverged.differences != []


def _selects(test: str, *numbers: int, commit: bool = False) -> list[Record]:
    """A stream of one ``SELECT <n>`` per number, then a commit if asked for."""
    stream = [statement(f'SELECT {n}', '()', test) for n in numbers]
    return [*stream, wire('commit', test)] if commit else stream


def test_each_killed_stream_of_a_polling_test_is_paired_with_one_it_begins(
    tmp_path: Path,
) -> None:
    """Two killed streams each begin one finished stream; one of them is more like the
    other's partner, and pairing by likeness alone would leave both unmatched."""
    killed = write_capture(
        tmp_path / 'a', _selects(POLLING, 1, 2), _selects(POLLING, 2, 1), exited=False
    )
    finished = write_capture(
        tmp_path / 'b', _selects(POLLING, 1, 2, 3, 4), _selects(POLLING, 2, 1, 3)
    )

    comparison = compare.compare(reading.load_capture(killed), reading.load_capture(finished))

    assert comparison.differences == []
    assert comparison.cut_short == [2, 0]


def test_each_killed_end_of_a_racing_test_accounts_for_a_unit_it_begins(tmp_path: Path) -> None:
    """Two killed ends, one beginning both units only the other side finished and one
    beginning only the first: each accounts for one, whichever end is tried first."""
    finished = write_capture(
        tmp_path / 'a',
        _selects(RACING, 1, 2, commit=True),
        _selects(RACING, 1, 3, commit=True),
        _selects(RACING, 2, 3, commit=True),
    )
    killed = write_capture(
        tmp_path / 'b',
        _selects(RACING, 2, 3, commit=True),
        _selects(RACING, 1),
        _selects(RACING, 1, 2),
        exited=False,
    )

    comparison = compare.compare(reading.load_capture(finished), reading.load_capture(killed))

    assert comparison.differences == []
