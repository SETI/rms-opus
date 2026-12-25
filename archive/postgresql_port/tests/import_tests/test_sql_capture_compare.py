"""The statement capture's comparer: what it calls a difference in any test.

The comparer is tried on captures written by hand. The tests the scheduler decides are
tried in ``test_sql_capture_timing.py``.
"""

import json
from pathlib import Path

import pytest

from import_tests.tools.sql_capture import compare, hook, normalize, reading
from opus_import.importdb import lock_name

from ._sql_capture_files import TEST, Record, statement, write_capture

#: A run's time window, in both zones, as the plugin records it.
CLOCK = {
    hook.CLOCK_START_UTC: '2026-03-04T10:00:00.250000',
    hook.CLOCK_END_UTC: '2026-03-04T10:30:00.750000',
    hook.CLOCK_START_LOCAL: '2026-03-04T02:00:00.250000',
    hook.CLOCK_END_LOCAL: '2026-03-04T02:30:00.750000',
}

#: The same length of run, a day later.
LATER_CLOCK = {key: value.replace('2026-03-04', '2026-03-05') for key, value in CLOCK.items()}


def _differences(first: Path, second: Path) -> list[compare.Difference]:
    """Return what the comparer finds between two capture directories."""
    return compare.compare(reading.load_capture(first), reading.load_capture(second)).differences


def _pair(
    tmp_path: Path,
    one: list[Record],
    two: list[Record],
    *,
    exited: bool = True,
    clock: dict[str, str] | None = None,
) -> list[compare.Difference]:
    """Write two one-stream captures and compare them."""
    return _differences(
        write_capture(tmp_path / 'a', one, exited=exited, clock=clock),
        write_capture(tmp_path / 'b', two, exited=exited, clock=clock),
    )


def test_equal_captures_are_equal_though_what_varies_between_runs_does_not(
    tmp_path: Path,
) -> None:
    """The schema's process id, a clock reading during the run, the temporary directory
    and a scratch file's random name are replaced."""
    first = write_capture(
        tmp_path / 'a',
        [
            statement('USE `opus_import_test_111`'),
            statement('INSERT INTO t VALUES (%s)', '(datetime.datetime(2026, 3, 4, 10, 4, 5),)'),
            statement('LOAD DATA', "('/tmp/pytest-of-me/pytest-3/x/rows.tsv',)"),
            statement('LOAD DATA', "['/tmp/round_trip_ab12cd_x.tsv']"),
        ],
        clock=CLOCK,
    )
    second = write_capture(
        tmp_path / 'b',
        [
            statement('USE `opus_import_test_222`'),
            statement('INSERT INTO t VALUES (%s)', '(datetime.datetime(2026, 3, 5, 10, 9, 10),)'),
            statement('LOAD DATA', "('/tmp/pytest-of-you/pytest-9/x/rows.tsv',)"),
            statement('LOAD DATA', "['/tmp/round_trip_zz99yy88.tsv']"),
        ],
        clock=LATER_CLOCK,
    )

    assert _differences(first, second) == []


def test_a_one_character_change_names_the_test_and_the_statement(tmp_path: Path) -> None:
    """The report shows the statement of each side, under the test that sent it."""
    first = write_capture(tmp_path / 'a', [statement('SELECT a FROM t'), statement('X')])
    second = write_capture(tmp_path / 'b', [statement('SELECT b FROM t'), statement('X')])
    one, two = reading.load_capture(first), reading.load_capture(second)

    comparison = compare.compare(one, two)

    (difference,) = comparison.differences
    assert difference.test == TEST
    assert difference.only_a == ('execute\tSELECT a FROM t\t()',)
    assert difference.only_b == ('execute\tSELECT b FROM t\t()',)
    assert TEST in compare.report(one, two, comparison)


def test_a_connection_id_given_to_kill_is_not_a_difference(tmp_path: Path) -> None:
    """The server's id for a connection, in the statement or as its parameter, is replaced;
    another parameter of the same shape is not."""
    (difference,) = _pair(
        tmp_path,
        [statement('KILL 41'), statement('KILL %s', '[33184]'), statement('SELECT %s', '[7]')],
        [statement('KILL 97'), statement('KILL %s', '[37565]'), statement('SELECT %s', '[8]')],
    )

    assert difference.only_a == ('execute\tSELECT %s\t[7]',)


def test_a_changed_parameter_is_a_difference(tmp_path: Path) -> None:
    """The parameters are compared as the text is."""
    assert (
        len(_pair(tmp_path, [statement('SELECT %s', '(1,)')], [statement('SELECT %s', '(2,)')]))
        == 1
    )


def test_an_added_statement_is_a_difference(tmp_path: Path) -> None:
    """A statement one side sent and the other did not is never set aside."""
    (difference,) = _pair(
        tmp_path, [statement('SELECT 1')], [statement('SELECT 1'), statement('SELECT 2')]
    )

    assert difference.only_b == ('execute\tSELECT 2\t()',)


def test_the_order_within_a_connection_matters_and_the_order_of_connections_does_not(
    tmp_path: Path,
) -> None:
    """Two connections race, so which sent first is nothing the code decides."""
    one, two = [statement('SELECT 1')], [statement('SELECT 2'), statement('SELECT 3')]
    forward = write_capture(tmp_path / 'a', one, two)
    swapped = write_capture(tmp_path / 'b', two, one)
    reordered = write_capture(tmp_path / 'c', one, [statement('SELECT 3'), statement('SELECT 2')])

    assert _differences(forward, swapped) == []
    assert len(_differences(forward, reordered)) > 0


def test_a_stream_or_a_test_one_side_lacks_is_a_difference(tmp_path: Path) -> None:
    """An added connection, and a test that sent nothing, are not overlooked."""
    first = write_capture(tmp_path / 'a', [statement('SELECT 1')])
    second = write_capture(
        tmp_path / 'b',
        [statement('SELECT 1')],
        [statement('SELECT 2')],
        [statement('SELECT 9', test='t::other (call)')],
    )

    notes = {d.note for d in _differences(first, second)}

    assert notes == {
        'a stream only the second capture has',
        'the test is only in the second capture',
    }


def test_a_stream_of_a_killed_process_is_compared_whole_outside_a_timing_test(
    tmp_path: Path,
) -> None:
    """Where a process stopped is the code's in any test that does not kill one."""
    differences = _pair(
        tmp_path,
        [statement('SELECT 1')],
        [statement('SELECT 1'), statement('SELECT 2')],
        exited=False,
    )

    assert len(differences) == 1


def test_the_command_exits_one_when_the_captures_differ(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Zero for equal captures, one for different ones, with the report on standard output."""
    first = write_capture(tmp_path / 'a', [statement('SELECT 1')])
    same = write_capture(tmp_path / 'b', [statement('SELECT 1')])
    other = write_capture(tmp_path / 'c', [statement('SELECT 2')])

    assert compare.main([str(first), str(same)]) == 0
    assert 'the captures are equal' in capsys.readouterr().out
    assert compare.main([str(first), str(other)]) == 1
    assert 'SELECT 2' in capsys.readouterr().out


@pytest.mark.parametrize('which', ['missing', 'empty', 'no-statement'])
def test_a_path_that_is_not_a_capture_is_an_error_not_an_equal_capture(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], which: str
) -> None:
    """A misspelled path, an empty directory and one whose files record no statement exit
    two, as a command-line error, naming the path; neither is read as a run that sent
    nothing and compared equal."""
    path = tmp_path / which
    if which == 'empty':
        path.mkdir()
    elif which == 'no-statement':
        write_capture(path)

    with pytest.raises(SystemExit) as exited:
        compare.main([str(path), str(path)])

    assert exited.value.code == 2
    error = capsys.readouterr()
    assert str(path) in error.err
    assert 'the captures are equal' not in error.out


def test_only_the_asked_for_number_of_differences_is_printed_in_full(tmp_path: Path) -> None:
    """The summary counts every difference and says how many the listing leaves out."""
    first = write_capture(tmp_path / 'a', *([statement(f'SELECT {n}')] for n in range(3)))
    second = write_capture(tmp_path / 'b', *([statement(f'SELECT {n + 10}')] for n in range(3)))
    one, two = reading.load_capture(first), reading.load_capture(second)
    comparison = compare.compare(one, two)

    text = compare.report(one, two, comparison, shown=1)

    count = len(comparison.differences)
    assert f'{count} differences in 1 tests' in text
    assert f'... {count - 1} more differences not shown' in text


def test_a_test_lock_is_compared_as_which_lock_is_which(tmp_path: Path) -> None:
    """A lock no import purpose names is numbered in its connection: two locks stay two
    and one lock stays one, and the report counts each such naming."""

    def locks(first: str, second: str, released: str) -> list[Record]:
        return [
            statement('SELECT GET_LOCK(%s, -1)', f"['opus:{first * 40}']"),
            statement('SELECT GET_LOCK(%s, -1)', f"['opus:{second * 40}']"),
            statement('SELECT RELEASE_LOCK(%s)', f"['opus:{released * 40}']"),
        ]

    base = reading.load_capture(write_capture(tmp_path / 'a', locks('a', 'b', 'a')))
    renamed = reading.load_capture(write_capture(tmp_path / 'b', locks('1', '2', '1')))
    swapped = reading.load_capture(write_capture(tmp_path / 'c', locks('1', '2', '2')))

    assert compare.compare(base, renamed).differences == []
    assert len(compare.compare(base, swapped).differences) == 1
    assert base.applications[normalize.LOCK_NUMBERED_NAMING] == 3


def test_a_different_import_lock_taken_is_a_difference(tmp_path: Path) -> None:
    """A lock made from the capture's schema and an import purpose is named by its purpose,
    so taking the generation lock where the registration lock was taken shows."""

    def taking(schema: str, purpose: str) -> list[Record]:
        return [
            statement(f'USE `{schema}`'),
            statement('SELECT GET_LOCK(%s, 10)', repr((lock_name(schema, purpose),))),
        ]

    register, generation = normalize.LOCK_PURPOSES[0][0], normalize.LOCK_PURPOSES[1][0]
    base = write_capture(tmp_path / 'a', taking('opus_import_test_111', register))
    same = write_capture(tmp_path / 'b', taking('opus_import_test_222', register))
    other = write_capture(tmp_path / 'c', taking('opus_import_test_222', generation))

    assert _differences(base, same) == []
    (difference,) = _differences(base, other)
    assert f'<LOCK opus_import_test_<PID>:{register}>' in difference.only_a[0]
    assert f'<LOCK opus_import_test_<PID>:{generation}>' in difference.only_b[0]


def test_an_import_lock_of_another_schema_is_a_difference(tmp_path: Path) -> None:
    """A lock is named by its schema as well as its purpose, the schema's process id
    masked: the same lock of another of the test's schemas shows, and the same schema in
    another run does not."""

    def taking(pid: int, case: str) -> list[Record]:
        schemas = [f'opus_import_test_{pid}_a', f'opus_import_test_{pid}_b']
        return [
            *(statement(f'USE `{schema}`') for schema in schemas),
            statement(
                'SELECT GET_LOCK(%s, 10)',
                repr((lock_name(f'opus_import_test_{pid}_{case}', normalize.LOCK_PURPOSES[0][0]),)),
            ),
        ]

    base = write_capture(tmp_path / 'a', taking(111, 'a'))
    same = write_capture(tmp_path / 'b', taking(222, 'a'))
    other = write_capture(tmp_path / 'c', taking(222, 'b'))

    assert _differences(base, same) == []
    (difference,) = _differences(base, other)
    assert '<LOCK opus_import_test_<PID>_a:' in difference.only_a[0]
    assert '<LOCK opus_import_test_<PID>_b:' in difference.only_b[0]


def test_the_order_of_a_previews_images_is_not_a_difference_but_the_images_are(
    tmp_path: Path,
) -> None:
    """The images come from a set, so only which ones there are is compared."""

    def preview(*urls: str) -> list[Record]:
        document = json.dumps({'viewables': [{'width': 1, 'url': url} for url in urls]})
        return [statement('INSERT INTO obs_preview VALUES (%s)', repr([document]))]

    base = write_capture(tmp_path / 'a', preview('a.jpg', 'b.jpg'))
    reordered = write_capture(tmp_path / 'b', preview('b.jpg', 'a.jpg'))
    other = write_capture(tmp_path / 'c', preview('a.jpg', 'c.jpg'))

    assert _differences(base, reordered) == []
    assert len(_differences(base, other)) == 1


@pytest.mark.parametrize(
    ('before', 'after'),
    [
        pytest.param(
            '(datetime.datetime(2026, 3, 4, 10, 5),)',
            '(datetime.datetime(2026, 3, 4, 10, 5, tzinfo=datetime.timezone.utc),)',
            id='a naive clock reading becomes aware',
        ),
        pytest.param(
            '(datetime.datetime(2026, 3, 4, 10, 5),)',
            '(datetime.datetime(2026, 3, 4, 2, 5),)',
            id='a UTC clock reading becomes local',
        ),
        pytest.param(
            "('2026-03-04 10:05:00',)",
            "('2026-03-04T10:05:00',)",
            id='a clock reading written as text changes its layout',
        ),
        pytest.param(
            '(datetime.datetime(2026, 1, 1, 0, 0),)',
            '(datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.timezone.utc),)',
            id='a naive time outside the run becomes aware',
        ),
        pytest.param(
            "('2026-01-01 00:00:00',)",
            "('1970-01-01 00:00:00',)",
            id='a time literal outside the run changes',
        ),
    ],
)
def test_what_the_code_chose_about_a_time_is_compared(
    tmp_path: Path, before: str, after: str
) -> None:
    """Only a clock reading inside the run's window is masked, and its mark keeps the zone,
    the type, whether it is aware and the text's layout; any other time is compared as it
    was sent."""
    differences = _pair(
        tmp_path,
        [statement('INSERT INTO t VALUES (%s)', before)],
        [statement('INSERT INTO t VALUES (%s)', after)],
        clock=CLOCK,
    )

    assert len(differences) == 1


def test_a_clock_reading_is_compared_as_sent_when_no_window_was_recorded(
    tmp_path: Path,
) -> None:
    """Without the run's window nothing is known to be the clock's, so nothing is masked."""
    one = reading.load_capture(
        write_capture(tmp_path / 'a', [statement('X', '(datetime.datetime(2026, 3, 4, 10, 5),)')])
    )

    assert one.applications[normalize.CLOCK_NAMING] == 0
    assert 'no time masked' in compare.report(one, one, compare.compare(one, one))


def test_a_sessions_expiry_is_masked_only_where_a_session_is_written(tmp_path: Path) -> None:
    """A session's expiry is the clock plus an age, so it is outside the window; it is
    masked in a write to ``django_session`` and nowhere else."""
    insert = 'INSERT INTO `django_session` (`session_key`, `expire_date`) VALUES (%s, %s)'
    session_differences = _pair(
        tmp_path / 's',
        [statement(insert, "('k', '2026-03-18 10:05:00.123456')")],
        [statement(insert, "('k', '2026-03-19 11:06:01.654321')")],
    )
    other_differences = _pair(
        tmp_path / 'o',
        [statement('INSERT INTO t VALUES (%s)', "('2026-03-18 10:05:00',)")],
        [statement('INSERT INTO t VALUES (%s)', "('2026-03-19 11:06:01',)")],
    )

    assert session_differences == []
    assert len(other_differences) == 1


@pytest.mark.parametrize(
    ('second', 'equal'),
    [
        ('datetime.datetime(2026, 3, 19, 11, 6, 1, 654321)', True),
        ('datetime.datetime(2026, 3, 19, 11, 6, 1, 654321, tzinfo=datetime.timezone.utc)', False),
    ],
    ids=['another-time', 'naive-to-aware'],
)
def test_a_sessions_expiry_as_a_datetime_is_masked_keeping_its_zone(
    tmp_path: Path, second: str, equal: bool
) -> None:
    """A ``datetime`` written as a session's expiry is masked, but naive stays apart from
    aware."""
    insert = 'INSERT INTO `django_session` (`expire_date`,`session_key`) VALUES(%s,%s)'
    differences = _pair(
        tmp_path,
        [statement(insert, "[datetime.datetime(2026, 3, 18, 10, 5, 0, 123456), 'k']")],
        [statement(insert, f"[{second}, 'k']")],
    )
    assert (differences == []) is equal


def _load_capture_with_file(directory: Path, content: bytes) -> Path:
    """Write a capture of one load of a file with the given content, kept as the hook keeps
    it."""
    directory.mkdir()
    rows = directory / 'rows.tsv'
    rows.write_bytes(content)
    record = {
        'test': TEST,
        'conn': 1,
        'kind': hook.KIND_EXECUTE,
        'sql': 'LOAD DATA LOCAL INFILE %s INTO TABLE `t` (`id`,`v`)',
        'params': "['/tmp/rows.tsv']",
        hook.INFILE_KEY: hook.describe_infile(str(rows), str(directory)),
    }
    rows.unlink()
    lines = [
        json.dumps({hook.PROCESS_KEY: {'pid': 1, 'argv': ['x']}}),
        json.dumps(record),
        json.dumps({hook.EXIT_KEY: {'how': hook.EXIT_ATEXIT, 'code': None}}),
    ]
    (directory / '1-1.jsonl').write_text('\n'.join(lines) + '\n')
    (directory / hook.RUN_RECORD_FILE).write_text(json.dumps({hook.RUN_RECORD_CLOCK: CLOCK}))
    return directory


def test_the_rows_a_load_reads_are_compared(tmp_path: Path) -> None:
    """A file's lines are normalized like a statement -- a clock reading in it is masked --
    and digested, so a changed value is a difference."""
    base = _load_capture_with_file(tmp_path / 'a', b'1\t2026-03-04 10:05:00\n')
    later = _load_capture_with_file(tmp_path / 'b', b'1\t2026-03-04 10:06:00\n')
    other = _load_capture_with_file(tmp_path / 'c', b'2\t2026-03-04 10:05:00\n')

    assert _differences(base, later) == []
    assert len(_differences(base, other)) == 1


def _write_capture_under(directory: Path, basetemp: str | None, *spellings: str) -> Path:
    """Write a capture of a run under a base temporary directory, with or without its record.

    The process's command line, a statement's text and a parameter each hold the directory.

    Parameters:
        directory: Where the capture goes.
        basetemp: The directory the run's paths start with.
        spellings: What the run record lists; none writes no record.

    Returns:
        The directory.
    """
    write_capture(
        directory,
        [
            statement(f"SELECT '{basetemp}/main0/rows.tsv'"),
            statement('INSERT INTO t VALUES (%s)', f"['{basetemp}/main0/logs/import.log']"),
        ],
    )
    path = directory / '1-1.jsonl'
    _, *rest = path.read_text().splitlines()
    argv = ['/anywhere/pytest/__main__.py', 'import_tests', f'--basetemp={basetemp}']
    header = json.dumps({hook.PROCESS_KEY: {'pid': 1, 'argv': argv}})
    path.write_text('\n'.join([header, *rest]) + '\n')
    if spellings:
        record = {hook.RUN_RECORD_BASETEMP: list(spellings)}
        (directory / hook.RUN_RECORD_FILE).write_text(json.dumps(record))
    return directory


def test_the_recorded_base_temporary_directory_is_replaced_wherever_it_appears(
    tmp_path: Path,
) -> None:
    """Two runs under different --basetemp directories are equal, each replacement counted:
    two in the statements and one in the command line."""
    first = _write_capture_under(tmp_path / 'a', '/scratch/run_a', '/scratch/run_a')
    second = _write_capture_under(tmp_path / 'b', '/elsewhere/b', '/elsewhere/b')
    one, two = reading.load_capture(first), reading.load_capture(second)
    comparison = compare.compare(one, two)

    assert comparison.differences == []
    assert one.applications[normalize.RECORDED_BASETEMP_NAMING] == 3
    assert two.applications[normalize.RECORDED_BASETEMP_NAMING] == 3
    text = compare.report(one, two, comparison)
    assert f'  {normalize.RECORDED_BASETEMP_NAMING}: 3, 3' in text


def test_without_a_run_record_a_chosen_base_temporary_directory_is_a_difference(
    tmp_path: Path,
) -> None:
    """Nothing is guessed from the text: an unrecorded directory stays as it was sent."""
    first = _write_capture_under(tmp_path / 'a', '/scratch/run_a')
    second = _write_capture_under(tmp_path / 'b', '/elsewhere/b')
    one = reading.load_capture(first)

    assert compare.compare(one, reading.load_capture(second)).differences != []
    assert one.applications[normalize.RECORDED_BASETEMP_NAMING] == 0


def test_a_spelling_inside_another_is_replaced_after_it(tmp_path: Path) -> None:
    """The longest spelling goes first, so a resolved path that extends the one given on
    the command line is replaced whole rather than leaving its tail."""
    first = _write_capture_under(
        tmp_path / 'a', '/scratch/run/real', '/scratch/run', '/scratch/run/real'
    )
    second = _write_capture_under(tmp_path / 'b', '/elsewhere/b', '/elsewhere/b')

    assert _differences(first, second) == []
