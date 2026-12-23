"""What the import and the web application share to talk to PostgreSQL.

`mysql_float` reads the value of a ``real`` PostgreSQL sends to 6 significant digits, the
precision MySQL sends a ``FLOAT`` with, so that both programs read the same number from
either brand.
`libpq_options` writes settings as the ``options`` value of a libpq connection, which the
server applies as the session starts, before any statement and outside any transaction.
"""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

#: The characters the server reads as separating ``options`` arguments, and its escape.
_OPTIONS_ESCAPED = frozenset(' \t\n\v\f\r\\')


def mysql_float(text: bytes | bytearray | memoryview) -> float:
    """Return a single-precision value's text as a value of 6 significant digits.

    MySQL sends a ``FLOAT`` to its client rounded to 6 significant digits; PostgreSQL
    sends a ``real`` with as many as it takes to name the stored value, up to 9. The text
    is read back to the stored binary32 value, which it names exactly, and that value is
    rounded to 6 significant digits. A search compares the stored value with its bounds
    on both brands; only what the client reads is rounded.

    Parameters:
        text: The ``real``'s text, as PostgreSQL sends it.

    Returns:
        The stored value to 6 significant digits, the value a MySQL client reads for the
        same ``FLOAT``.
    """
    stored = struct.unpack('f', struct.pack('f', float(bytes(text))))[0]
    return float(f'{stored:.6g}')


def libpq_options(settings: Mapping[str, str]) -> str:
    """Return settings as the ``options`` value of a libpq connection.

    Each setting is one ``-c name=value`` argument. The server splits ``options`` into
    arguments at unescaped ASCII white space, reading a backslash as an escape, so each
    backslash and ASCII white-space character of a setting is escaped with a backslash.

    Parameters:
        settings: Each setting's value by its name, in the order to give them. A value
            that names an identifier, such as ``search_path``, is given quoted as the
            server should read it.

    Returns:
        The arguments, separated by single spaces; the empty string for no setting.
    """
    arguments = []
    for name, value in settings.items():
        setting = f'{name}={value}'
        escaped = ''.join('\\' + char if char in _OPTIONS_ESCAPED else char for char in setting)
        arguments.append('-c ' + escaped)
    return ' '.join(arguments)
