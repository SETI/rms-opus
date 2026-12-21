"""A pytest plugin that records every statement a run of the suite sends to MySQL.

Load it with ``-p import_tests.tools.sql_capture.plugin`` and name an empty directory in
``OPUS_SQL_CAPTURE_DIR``; run pytest with ``PYTHONHASHSEED=0`` as well, which makes the
order of anything built from a set of strings the same in this process as the pipeline's
subprocesses already have it. `import_tests.tools.sql_capture.hook` says how a statement is
recorded; `import_tests.tools.sql_capture.compare` reads the directory back.

The plugin installs the hook in the pytest process and puts the directory that holds
``sitecustomize.py`` on ``PYTHONPATH``, so that every Python process the suite starts
records too. It records nothing about a test but its id: each statement carries
``PYTEST_CURRENT_TEST`` as it is sent, and a subprocess carries the value it was started
under. About the run it records two things, in `hook.RUN_RECORD_FILE`: pytest's base
temporary directory, which the run's paths start with and which differs between two runs,
so that the comparer replaces exactly that directory and not whatever looks like one; and
the run's time window, from before the first statement to after the last, so that the
comparer masks a time only when it is the clock's during the run.
"""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path

import pytest

from import_tests.tools.sql_capture import hook

#: The directory holding ``sitecustomize.py``.
STARTUP_DIRECTORY = Path(__file__).resolve().parent / 'startup'

#: The environment variable Python reads extra import directories from.
PYTHONPATH_ENV_VAR = 'PYTHONPATH'

#: Where the run's start is kept between `pytest_configure` and `pytest_unconfigure`.
_CLOCK_START = pytest.StashKey[tuple[str, str]]()


def _now() -> tuple[str, str]:
    """Return the wall-clock time as UTC and as local time, naive, in ISO format.

    Returns:
        The time in UTC, then the local time.
    """
    utc = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    return utc.isoformat(), datetime.datetime.now().isoformat()


def pytest_configure(config: pytest.Config) -> None:
    """Start recording, in this process and in every process it starts.

    Parameters:
        config: The pytest configuration, where the run's start time is kept.

    Raises:
        pytest.UsageError: If ``OPUS_SQL_CAPTURE_DIR`` names no directory that exists
            and holds no capture already, which would mix two runs.
    """
    named = os.environ.get(hook.CAPTURE_DIR_ENV_VAR)
    if not named:
        raise pytest.UsageError(f'{hook.CAPTURE_DIR_ENV_VAR} must name the capture directory')
    directory = Path(named)
    if not directory.is_dir():
        raise pytest.UsageError(f'{directory} is not a directory')
    if any(directory.glob('*.jsonl')) or (directory / hook.RUN_RECORD_FILE).exists():
        raise pytest.UsageError(f'{directory} already holds a capture')
    config.stash[_CLOCK_START] = _now()
    hook.install_for_driver(str(directory))
    existing = os.environ.get(PYTHONPATH_ENV_VAR)
    os.environ[PYTHONPATH_ENV_VAR] = os.pathsep.join(
        [str(STARTUP_DIRECTORY)] + ([existing] if existing else [])
    )


@pytest.fixture(scope='session', autouse=True)
def _record_base_temporary_directory(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Write the run's base temporary directory to `hook.RUN_RECORD_FILE`.

    Every spelling the run's statements and command line may hold is listed: the
    directory pytest resolved, and ``--basetemp`` as it was given when that differs.

    Parameters:
        request: The fixture request, for the command line's ``--basetemp``.
        tmp_path_factory: pytest's factory of temporary directories.
    """
    resolved = str(tmp_path_factory.getbasetemp())
    spellings = [resolved]
    given = request.config.option.basetemp
    if given is not None and str(given) != resolved:
        spellings.append(str(given))
    record = {hook.RUN_RECORD_BASETEMP: spellings}
    directory = Path(os.environ[hook.CAPTURE_DIR_ENV_VAR])
    (directory / hook.RUN_RECORD_FILE).write_text(json.dumps(record) + '\n', encoding='utf-8')


def pytest_unconfigure(config: pytest.Config) -> None:
    """Add the run's time window to `hook.RUN_RECORD_FILE`, once every test has finished.

    A run that wrote no record, because it collected no test, gets none.

    Parameters:
        config: The pytest configuration, which holds the run's start time.
    """
    path = Path(os.environ[hook.CAPTURE_DIR_ENV_VAR]) / hook.RUN_RECORD_FILE
    if _CLOCK_START not in config.stash or not path.exists():
        return
    start_utc, start_local = config.stash[_CLOCK_START]
    end_utc, end_local = _now()
    record = json.loads(path.read_text(encoding='utf-8'))
    record[hook.RUN_RECORD_CLOCK] = {
        hook.CLOCK_START_UTC: start_utc,
        hook.CLOCK_START_LOCAL: start_local,
        hook.CLOCK_END_UTC: end_utc,
        hook.CLOCK_END_LOCAL: end_local,
    }
    path.write_text(json.dumps(record) + '\n', encoding='utf-8')
