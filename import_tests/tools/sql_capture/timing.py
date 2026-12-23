"""How the tests whose statements the scheduler decides are compared.

Two captures of one tree differ in a few tests, and in each for a reason two captures show
(`TIMING_DEPENDENT_TESTS`). Each such test is in one of two classes.

**Polling** (`POLLING_TESTS`). A process or the test itself waits for something by asking
the database again and again, so how many times it asks varies; or a process is killed,
so where its last statements stop varies. Everything else is fixed. Such a test is
compared statement by statement within each stream, as every other test is, after:

* each statement (or run of statements) on the named allow-list `POLLS` is removed, and
  a connection the test opened for nothing but such statements is removed whole;
* a stream of a process that was killed (`reading.Stream.cut_short`) is compared up to
  where it stops: it must be the start of its partner on the other side.

**Racing** (`RACING_TESTS`). Several importer processes race for the bundles of one schema
and for new mult ids, or two threads race into a deadlock, so which process sends which
statements, with which bundle numbers, process ids and mult ids, and in what order, is
not the same twice even within one process. Such a test is compared in this bounded form:

* the set of statement texts (kind and text, no parameters): a text one side sent and the
  other did not is a difference;
* the set of transaction units -- the texts of a stream from one ``COMMIT`` or
  ``ROLLBACK`` to the next, that one included -- so a statement moved across a commit, a
  commit dropped or a statement added inside a unit is a difference; the unfinished last
  unit of a killed process need only begin a unit the other side has, and stands for
  one unit the other side finished that this side did not; a unit in `VICTIM_UNITS` is
  compared without its ending, and the endings of such units as a set;
* for each statement text, the set of distinct parameter lists, after the values named in
  `RACE_COLUMNS` are masked; the texts in `RACE_PARAMETERS` are left out of this part
  only, and the units in `OPTIONAL_UNITS` out of all three.

What a racing test leaves uncompared is therefore: the order of the units within a stream,
how many times each statement or unit was sent, the masked values, the parameters of
the `RACE_PARAMETERS` texts, and which unit of a deadlocked pair the server rolled back.
The report counts each.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from import_tests.tools.sql_capture import hook, reading

#: The tests compared as polling tests, each named as the test's id without its phase.
POLLING_TESTS = frozenset(
    {
        'import_tests/test_concurrent_import.py::test_an_importer_that_finds_nothing_waits_for_a_registration_in_progress',
        'import_tests/test_coordinator.py::test_a_bundle_lost_twice_fails_and_nothing_is_finalized',
        'import_tests/test_coordinator.py::test_an_importer_whose_lock_connection_is_killed_aborts_its_bundle',
        'import_tests/test_coordinator.py::test_no_reader_sees_an_importer_before_it_holds_its_lock',
        'import_tests/test_generations.py::test_the_closing_invocations_write_the_pending_generation_alone',
        'import_tests/test_generations.py::test_a_writer_of_the_served_rows_holds_a_begin_off',
        'import_tests/test_generations.py::test_a_lost_queue_importer_in_a_pending_generation_keeps_the_served_rows',
    }
)

#: The tests compared as racing tests.
RACING_TESTS = frozenset(
    {
        'import_tests/test_concurrent_import.py::test_every_invocation_succeeds_and_logs_no_error',
        'import_tests/test_coordinator.py::test_a_killed_importer_frees_its_lock_and_its_bundle_is_imported_again',
        'import_tests/test_coordinator.py::test_two_interrupts_abort_and_a_rerun_resumes_to_the_same_result',
        'import_tests/test_coordinator.py::test_a_recovery_deletes_rows_in_tables_created_after_it_connected',
        'import_tests/test_session_layer.py::test_a_deadlock_is_retryable',
    }
)

#: Every test whose statements the scheduler decides.
TIMING_DEPENDENT_TESTS = POLLING_TESTS | RACING_TESTS


def test_name(test: str) -> str:
    """Return a test's id without its phase, as the sets above name it.

    Parameters:
        test: A test's id with its phase, as a capture holds it.

    Returns:
        The id alone.
    """
    return test.rsplit(' (', 1)[0]


@dataclass(frozen=True)
class Poll:
    """A statement, or a run of statements, that a waiting process sends a varying number
    of times.

    Attributes:
        name: What it is, as the report counts its removals.
        texts: The kind and text of each statement of the run, in order, as a line starts
            (``kind\\ttext``); the parameters are not looked at.
    """

    name: str
    texts: tuple[str, ...]


def _execute(text: str) -> str:
    """Return the start of an ``execute`` line of a text."""
    return f'{hook.KIND_EXECUTE}\t{reading.escape(text)}'


_COMMIT = f'{hook.KIND_WIRE_PREFIX}commit\t'
_ROLLBACK = f'{hook.KIND_WIRE_PREFIX}rollback\t'

#: The polls, by the statements they send. The first three are the import's, each ending
#: in a commit: an importer asking whether it still holds its lock while it waits; a
#: coordinator asking whether an importer's lock is still held; and a coordinator's
#: recovery locking a bundle's registry row, on a connection of its own, and finding its
#: importer not lost, which it does on each pass while an importer looks lost. The rest
#: are the suite's own: what a test reads, on a connection of its own, until what it waits
#: for has happened.
POLLS = (
    Poll(
        'importer checks it still holds its lock',
        (_execute('SELECT IS_USED_LOCK(%s) = CONNECTION_ID()'), _COMMIT),
    ),
    Poll('coordinator checks an importer lock', (_execute('SELECT IS_USED_LOCK(%s)'), _COMMIT)),
    Poll(
        "coordinator finds a bundle's importer not lost",
        (
            _execute('SET SESSION wait_timeout = %s'),
            _execute(
                'SELECT `state`,`process_id`,`losses` FROM `import_bundle` WHERE '
                '`bundle_number`=%s FOR UPDATE SKIP LOCKED'
            ),
            _COMMIT,
        ),
    ),
    Poll(
        'test waits for a lock request',
        (
            _execute(
                'SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE INFO LIKE '
                "'SELECT GET_LOCK(%%' AND ID <> CONNECTION_ID()"
            ),
        ),
    ),
    Poll(
        'test waits for a table',
        (
            _execute(
                'SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = %s AND '
                'table_name = %s'
            ),
        ),
    ),
    Poll(
        'test waits for obs_files',
        (
            _execute(
                'SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE() '
                "AND table_name = 'obs_files'"
            ),
        ),
    ),
    Poll('test waits for file rows', (_execute('SELECT COUNT(*) FROM obs_files'),)),
    Poll(
        'test waits for an importer',
        (_execute('SELECT process_id, pid, state FROM import_process ORDER BY process_id'),),
    ),
    Poll(
        'test waits for an import in progress',
        (_execute("SELECT 1 FROM import_bundle WHERE state = 'importing'"),),
    ),
    Poll(
        'test waits for a chunk committed',
        (
            _execute(
                "SELECT COUNT(*) FROM import_bundle WHERE bundle_id = %s AND state = 'importing' "
                'AND rows_done > 0'
            ),
        ),
    ),
    Poll(
        'test waits for a bundle to leave importing',
        (
            _execute(
                "SELECT COUNT(*) FROM import_bundle WHERE bundle_id = %s AND state = 'importing'"
            ),
        ),
    ),
    Poll(
        'test waits for a bundle state',
        (_execute('SELECT state, process_id, losses FROM import_bundle WHERE bundle_id = %s'),),
    ),
    Poll(
        'test waits for an open write',
        (
            _execute(
                'SELECT COUNT(*) FROM information_schema.innodb_trx t JOIN '
                'information_schema.processlist p ON p.id = t.trx_mysql_thread_id WHERE p.db = '
                '%s AND t.trx_rows_modified > 0'
            ),
        ),
    ),
)

#: What a connection sends besides its statements: removed with them when nothing else is
#: left.
_SETUP_KINDS = frozenset(
    {
        hook.KIND_CONNECT,
        f'{hook.KIND_WIRE_PREFIX}set_character_set',
        f'{hook.KIND_WIRE_PREFIX}autocommit',
        f'{hook.KIND_WIRE_PREFIX}close',
    }
)

#: What the import sends to open a connection, by kind and text, each followed by a
#: commit: removed with a poll when nothing else is left, as `_SETUP_KINDS` is.
_OPENING = re.compile(
    rf'^({re.escape(hook.KIND_EXECUTE)}\t'
    r'(USE `[^`]*`'
    r'|\\nSELECT `TABLE_NAME` FROM `INFORMATION_SCHEMA`\.`TABLES` WHERE\\n`TABLE_TYPE`='
    r"'BASE TABLE' AND `TABLE_SCHEMA`=%s"
    r'|SELECT VERSION\(\)'
    r"|set sql_mode = '[A-Z_,]*'"
    r'|SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED'
    r'|SELECT @@GLOBAL\.local_infile, @@GLOBAL\.log_bin)'
    rf'|{re.escape(_COMMIT)})$'
)


def _opening_or_setup(line: str) -> bool:
    """Return whether a line is part of opening a connection rather than of its work."""
    return line.split('\t', 1)[0] in _SETUP_KINDS or _OPENING.match(kind_and_text(line)) is not None


#: What a connection opened only to poll is counted under.
POLL_CONNECTION_NAMING = 'a connection opened only to poll'


@dataclass(frozen=True)
class RaceColumn:
    """A value a racing test's statements carry that the race chooses.

    Attributes:
        name: What it is, as the report counts its maskings.
        table: The table whose statements carry it, or None for any table.
        columns: The columns it is assigned to or compared with.
    """

    name: str
    table: str | None
    columns: frozenset[str]


#: The values masked in a racing test's parameters. An importer's process id is its place
#: in the order the importers registered; a mult id is its place in the order the
#: importers first met the value; a mult's rank, and the mult id a table of contents
#: lists, follow from those.
RACE_COLUMNS = (
    RaceColumn('importer process id', None, frozenset({'process_id'})),
    RaceColumn('mult id', 'mult', frozenset({'id', 'disp_rank'})),
    RaceColumn('mult id a partable lists', 'partables__new', frozenset({'trigger_val'})),
    RaceColumn('mult id a table name lists', 'table_names__new', frozenset({'target_name'})),
)

#: What masking a loaded file's mult id columns is counted under.
MULT_FILE_NAMING = 'mult id columns of a loaded file'

#: The statement texts whose parameters a racing test does not compare, each a regular
#: expression matched against the line's kind and text, with why the race decides them.
RACE_PARAMETERS = (
    (
        'a bundle range cleared or read: which bundle an importer took or lost',
        re.compile(
            r'^execute\t(DELETE FROM|SELECT MAX\(`id`\) FROM) `\w+` WHERE '
            r'`(obs_general_)?id` BETWEEN %s AND %s$'
        ),
    ),
    (
        'a lost bundle returned to pending: which bundle was lost',
        re.compile(r'^execute\tUPDATE `import_bundle` SET `finished_at`=%s,`losses`=%s,'),
    ),
    (
        'a bundle claimed or finished: which bundle which importer took',
        re.compile(r'^execute\tUPDATE `import_bundle` SET '),
    ),
    (
        'an importer lock asked about: which importer',
        re.compile(r'^execute\tSELECT IS_USED_LOCK\(%s\)'),
    ),
    (
        "the suite's reads of the bundle it interrupted: which bundle that was",
        re.compile(
            r'^execute\t(SELECT `id` FROM `obs_general_rows` WHERE `bundle_id`=%s'
            r'|SELECT COUNT\(\*\) FROM obs_files WHERE obs_general_id >= %s'
            r'|SELECT bundle_id, first_id, first_id \+ id_capacity FROM import_bundle'
            r'|SELECT state, process_id, losses FROM import_bundle WHERE bundle_id = %s)'
        ),
    ),
)

#: Units a race may add to one side alone: a mult insert that lost the race for its value
#: to another importer, which rolls back and reads the winner's id.
OPTIONAL_UNITS = (
    (
        'a mult insert that lost the race and rolled back',
        (
            _execute(
                'INSERT INTO `mult` (`display`,`field_id`,`grouping`,`id`,`label`,`pin`,'
                '`value`) VALUES(%s,%s,%s,%s,%s,%s,%s)'
            ),
            _ROLLBACK,
        ),
    ),
)


def kind_and_text(line: str) -> str:
    """Return a line's kind and text, without its parameters."""
    kind, text, _ = line.split('\t', 2)
    return f'{kind}\t{text}'


def _parameters(line: str) -> str:
    """Return a line's parameters."""
    return line.split('\t', 2)[2]


def remove_polls(
    stream: reading.Stream, removed: Counter[str], polls: Sequence[Poll] = POLLS
) -> reading.Stream | None:
    """Return a stream without its polls, or None if it was a connection only for polls.

    Parameters:
        stream: One stream.
        removed: Where to count what was removed, by the poll's name.
        polls: The allow-list.

    Returns:
        The stream left.
    """
    kept: list[str] = []
    statements = stream.statements
    index = 0
    removed_any = False
    while index < len(statements):
        for poll in polls:
            run = statements[index : index + len(poll.texts)]
            if len(run) == len(poll.texts) and all(
                kind_and_text(line) == text for line, text in zip(run, poll.texts, strict=True)
            ):
                removed[poll.name] += 1
                index += len(poll.texts)
                removed_any = True
                break
        else:
            kept.append(statements[index])
            index += 1
    if removed_any and all(_opening_or_setup(line) for line in kept):
        removed[POLL_CONNECTION_NAMING] += 1
        return None
    return reading.Stream(stream.process, tuple(kept), stream.cut_short)


def is_prefix(shorter: Sequence[str], longer: Sequence[str]) -> bool:
    """Return whether one sequence begins the other."""
    return len(shorter) <= len(longer) and tuple(longer[: len(shorter)]) == tuple(shorter)


def largest_matching(partners: Sequence[Sequence[int]]) -> dict[int, int]:
    """Pair items one to one, as many pairs as the allowed pairings admit.

    Each item of one kind is tried in turn, and an item of the other kind it may take but
    an earlier one holds is taken over when that earlier one can move to another of its
    own (Kuhn's augmenting paths). The result is a largest matching: no assignment pairs
    more, which taking the first allowed partner each time does not ensure.

    Parameters:
        partners: For each item of the first kind, by index, the indices of the items of
            the second kind it may be paired with, in order of preference.

    Returns:
        For each paired item of the second kind, the index of its partner.
    """
    owner: dict[int, int] = {}

    def claim(item: int, tried: set[int]) -> bool:
        for other in partners[item]:
            if other not in tried:
                tried.add(other)
                if other not in owner or claim(owner[other], tried):
                    owner[other] = item
                    return True
        return False

    for item in range(len(partners)):
        claim(item, set())
    return owner


#: Units whose ending the server decides: two transactions that deadlock, each the body
#: of one, of which the server rolls one back and the other commits. Such a unit is
#: compared with its ending set aside, and the endings these units have between them are
#: compared as a set, so one side rolling neither or both back is a difference.
VICTIM_UNITS = (
    (
        'a deadlocked pair: which transaction the server rolled back',
        (
            (
                _execute('UPDATE pair SET n = n + 1 WHERE id = 1'),
                _execute('UPDATE pair SET n = n + 1 WHERE id = 2'),
            ),
            (
                _execute('UPDATE pair SET n = n + 1 WHERE id = 2'),
                _execute('UPDATE pair SET n = n + 1 WHERE id = 1'),
            ),
        ),
    ),
)

#: What stands for the ending of a `VICTIM_UNITS` unit.
VICTIM_ENDING = '<COMMIT OR ROLLBACK>'


def _victim_unit(texts: tuple[str, ...]) -> str | None:
    """Return the name of the `VICTIM_UNITS` entry a unit's texts are, or None."""
    if not texts or texts[-1] not in (_COMMIT, _ROLLBACK):
        return None
    for name, bodies in VICTIM_UNITS:
        if texts[:-1] in bodies:
            return name
    return None


def units(stream: reading.Stream) -> tuple[list[tuple[str, ...]], tuple[str, ...] | None]:
    """Split a stream into its transaction units.

    Parameters:
        stream: One stream.

    Returns:
        The units that end in a commit or a rollback, as lines, then what follows the last
        of them (None when nothing does).
    """
    closed: list[tuple[str, ...]] = []
    current: list[str] = []
    for line in stream.statements:
        current.append(line)
        if kind_and_text(line) in (_COMMIT, _ROLLBACK):
            closed.append(tuple(current))
            current = []
    return closed, (tuple(current) if current else None)


def unit_texts(unit: Sequence[str]) -> tuple[str, ...]:
    """Return a unit's statements by kind and text."""
    return tuple(kind_and_text(line) for line in unit)


def _split_items(parameters: str) -> list[str] | None:
    """Split a parameter list's text into its top-level items, or None if it is not a list.

    Parameters:
        parameters: A ``repr`` of a list or tuple, normalized.

    Returns:
        Each item's text.
    """
    text = parameters.strip()
    if len(text) < 2 or text[0] not in '[(' or text[-1] not in '])':
        return None
    items: list[str] = []
    depth = 0
    quote: str | None = None
    start = 1
    index = 1
    while index < len(text) - 1:
        char = text[index]
        if quote is not None:
            if char == '\\':
                index += 1
            elif char == quote:
                quote = None
        elif char in '\'"':
            quote = char
        elif char in '([{<':
            depth += 1
        elif char in ')]}>':
            depth -= 1
        elif char == ',' and depth == 0:
            items.append(text[start:index].strip())
            start = index + 1
        index += 1
    last = text[start : len(text) - 1].strip()
    if last:
        items.append(last)
    return items


_INSERT = re.compile(r'^INSERT INTO `(\w+)` \(([^)]*)\) VALUES')
_TABLE = re.compile(r'^(?:UPDATE|DELETE FROM|SELECT .*? FROM) `(\w+)`')
_COLUMN_BEFORE = re.compile(r'`(\w+)`[^`]*$')


def placeholder_columns(text: str) -> tuple[str | None, list[str | None]]:
    """Return the table a statement writes or reads, and the column of each placeholder.

    Parameters:
        text: The statement, escaped as a line holds it.

    Returns:
        The table (None when the statement names none in a known form), and per ``%s``
        in order the column it is assigned to or compared with, None where none is named.
    """
    insert = _INSERT.match(text)
    if insert is not None:
        columns = [name.strip().strip('`') for name in insert.group(2).split(',')]
        count = text.count('%s')
        return insert.group(1), [columns[i % len(columns)] for i in range(count)]
    table = _TABLE.match(text)
    found: list[str | None] = []
    for match in re.finditer('%s', text):
        before = _COLUMN_BEFORE.search(text[: match.start()])
        found.append(None if before is None else before.group(1))
    return (None if table is None else table.group(1)), found


def mask_race_columns(line: str, masked: Counter[str]) -> str:
    """Return a line with every value of `RACE_COLUMNS` masked in its parameters.

    A loaded file's digest is replaced by the one taken with its mult id columns emptied.

    Parameters:
        line: One normalized line.
        masked: Where to count the masks applied.

    Returns:
        The line.
    """
    kind, text, parameters = line.split('\t', 2)
    if reading.INFILE_MARK_START in parameters:
        parameters, replaced = reading.WHOLE_DIGEST.subn('', parameters)
        masked[MULT_FILE_NAMING] += replaced
        return f'{kind}\t{text}\t{parameters}'
    table, columns = placeholder_columns(text)
    items = _split_items(parameters)
    if table is None or items is None or len(items) != len(columns):
        return line
    changed = False
    for index, column in enumerate(columns):
        for race in RACE_COLUMNS:
            if column in race.columns and race.table in (None, table):
                items[index] = '<RACE>'
                masked[race.name] += 1
                changed = True
    if not changed:
        return line
    opening, closing = parameters.strip()[0], parameters.strip()[-1]
    return f'{kind}\t{text}\t{opening}{", ".join(items)}{closing}'


def _optional_unit(unit: tuple[str, ...]) -> str | None:
    """Return the name of the optional unit a unit is, or None."""
    for name, texts in OPTIONAL_UNITS:
        if unit == texts:
            return name
    return None


def _race_parameter(text: str) -> str | None:
    """Return the name of the `RACE_PARAMETERS` entry a line's kind and text match, or None."""
    for name, pattern in RACE_PARAMETERS:
        if pattern.search(text) is not None:
            return name
    return None


@dataclass
class RacingSide:
    """What a racing test's comparison reads from one capture's streams.

    Attributes:
        texts: Every statement text.
        closed: Every unit that ends in a commit or a rollback.
        open_ends: What follows a stream's last commit or rollback, and whether the
            stream was cut short.
        parameters: For each text, the distinct parameter lists, masked.
    """

    texts: set[str]
    closed: set[tuple[str, ...]]
    open_ends: list[tuple[tuple[str, ...], bool]]
    parameters: dict[str, set[str]]


def racing_side(
    streams: Iterable[reading.Stream], account: Callable[[str, int], None]
) -> RacingSide:
    """Read one capture's streams of a racing test.

    Parameters:
        streams: The test's streams in one capture.
        account: Called with a name and a count for each thing set aside or masked.

    Returns:
        What the comparison reads.
    """
    side = RacingSide(set(), set(), [], {})
    masked: Counter[str] = Counter()
    endings: dict[str, set[str]] = {}
    for stream in streams:
        closed, open_end = units(stream)
        kept: list[tuple[str, ...]] = []
        for unit in closed:
            texts = unit_texts(unit)
            name = _optional_unit(texts)
            if name is not None:
                account(name, 1)
                continue
            name = _victim_unit(texts)
            if name is not None:
                account(name, 1)
                endings.setdefault(name, set()).add(texts[-1])
                side.closed.add((*texts[:-1], VICTIM_ENDING))
            else:
                side.closed.add(texts)
            kept.append(unit)
        if open_end is not None:
            side.open_ends.append((unit_texts(open_end), stream.cut_short))
            kept.append(open_end)
        for line in (line for unit in kept for line in unit):
            text = kind_and_text(line)
            side.texts.add(text)
            name = _race_parameter(text)
            if name is not None:
                account(name, 1)
                continue
            masked_line = mask_race_columns(line, masked)
            side.parameters.setdefault(text, set()).add(_parameters(masked_line))
    for name, count in masked.items():
        account(name, count)
    for name, seen in endings.items():
        side.closed.add((f'{VICTIM_ENDING} of {name}:', *sorted(seen)))
    return side


@dataclass(frozen=True)
class RacingDifference:
    """One way two captures of a racing test disagree.

    Attributes:
        note: What kind of difference it is.
        only_a: The first capture's side of it.
        only_b: The second's.
    """

    note: str
    only_a: tuple[str, ...]
    only_b: tuple[str, ...]


def _open_end_found(end: tuple[str, ...], cut_short: bool, other: RacingSide) -> bool:
    """Return whether a stream's last, unfinished statements are matched on the other side.

    A killed process's last statements need only begin a unit the other side has; any
    other stream's must equal one of the other side's unfinished ends.
    """
    if cut_short:
        return any(is_prefix(end, unit) for unit in other.closed) or any(
            is_prefix(end, unit) for unit, _ in other.open_ends
        )
    return any(end == unit for unit, _ in other.open_ends)


def _unmatched_units(
    units_only_here: set[tuple[str, ...]], other: RacingSide
) -> list[tuple[str, ...]]:
    """Return the units one side alone finished that no killed process of the other began.

    Each unfinished end of a killed process on the other side accounts for at most one
    unit it begins: the transaction the process was killed in. The ends are paired with
    the units as a largest matching (`largest_matching`), so an end that begins several
    units never takes the one another end alone could account for.

    Parameters:
        units_only_here: The units one side finished and the other did not.
        other: The other side.

    Returns:
        The units left, sorted.
    """
    killed = [end for end, cut_short in other.open_ends if cut_short]
    finished = sorted(units_only_here)
    begun = largest_matching(
        [[n for n, unit in enumerate(finished) if is_prefix(end, unit)] for end in killed]
    )
    return [unit for n, unit in enumerate(finished) if n not in begun]


def compare_racing(left: RacingSide, right: RacingSide) -> list[RacingDifference]:
    """Compare two captures of a racing test in the bounded form the module describes.

    Parameters:
        left: The first capture's side.
        right: The second's.

    Returns:
        One difference per text, unit or parameter set the two do not share.
    """
    found: list[RacingDifference] = []
    only_a = sorted(left.texts - right.texts)
    only_b = sorted(right.texts - left.texts)
    if only_a or only_b:
        found.append(
            RacingDifference('statement texts only one side sent', tuple(only_a), tuple(only_b))
        )
    found.extend(
        RacingDifference('a transaction unit only the first capture has', unit, ())
        for unit in _unmatched_units(left.closed - right.closed, right)
    )
    found.extend(
        RacingDifference('a transaction unit only the second capture has', (), unit)
        for unit in _unmatched_units(right.closed - left.closed, left)
    )
    for end, cut_short in left.open_ends:
        if not _open_end_found(end, cut_short, right):
            found.append(
                RacingDifference('unfinished statements only the first capture has', end, ())
            )
    for end, cut_short in right.open_ends:
        if not _open_end_found(end, cut_short, left):
            found.append(
                RacingDifference('unfinished statements only the second capture has', (), end)
            )
    for text in sorted(set(left.parameters) & set(right.parameters)):
        one, two = left.parameters[text], right.parameters[text]
        if one != two:
            found.append(
                RacingDifference(
                    f'parameters of {text.split(chr(9), 1)[1][:80]!r} differ',
                    tuple(f'{text}\t{p}' for p in sorted(one - two)),
                    tuple(f'{text}\t{p}' for p in sorted(two - one)),
                )
            )
    return found
