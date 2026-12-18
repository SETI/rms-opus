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
under.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from import_tests.tools.sql_capture import hook

#: The directory holding ``sitecustomize.py``.
STARTUP_DIRECTORY = Path(__file__).resolve().parent / 'startup'

#: The environment variable Python reads extra import directories from.
PYTHONPATH_ENV_VAR = 'PYTHONPATH'


def pytest_configure(config: pytest.Config) -> None:
    """Start recording, in this process and in every process it starts.

    Parameters:
        config: The pytest configuration, unused.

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
    if any(directory.glob('*.jsonl')):
        raise pytest.UsageError(f'{directory} already holds a capture')
    hook.install_for_driver(str(directory))
    existing = os.environ.get(PYTHONPATH_ENV_VAR)
    os.environ[PYTHONPATH_ENV_VAR] = os.pathsep.join(
        [str(STARTUP_DIRECTORY)] + ([existing] if existing else [])
    )
