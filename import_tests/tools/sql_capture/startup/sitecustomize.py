"""Start recording MySQL statements in any Python process that has a capture directory.

Python imports a module named ``sitecustomize`` at startup from the first directory on its
path that has one. The capture plugin puts this directory on ``PYTHONPATH``, so the
pipeline's subprocesses -- which inherit the environment -- record from their first
statement. A process without ``OPUS_SQL_CAPTURE_DIR`` does nothing here, and neither does
one that cannot import the driver, which cannot send a statement.

The hook module is loaded by path, so that nothing of the repository need be importable.
"""

import importlib.util
import os
import pathlib
import sys

_DIRECTORY = os.environ.get('OPUS_SQL_CAPTURE_DIR')
_HOOK = pathlib.Path(__file__).resolve().parent.parent / 'hook.py'

if _DIRECTORY and importlib.util.find_spec('MySQLdb') is not None:
    _SPEC = importlib.util.spec_from_file_location('opus_sql_capture_hook', _HOOK)
    assert _SPEC is not None
    assert _SPEC.loader is not None
    _MODULE = importlib.util.module_from_spec(_SPEC)
    # Registered before it runs, because a dataclass or a thread-local in it looks its own
    # module up by name.
    sys.modules[_SPEC.name] = _MODULE
    _SPEC.loader.exec_module(_MODULE)
    _MODULE.install_for_driver(_DIRECTORY)
