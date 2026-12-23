"""The exceptions the import's database layer raises.

Every module of `opus_import.importdb` raises these, so they sit below all of them.
"""

from __future__ import annotations


class ImportDBError(Exception):
    """Raised when a database operation fails; always aborts the import."""


class RollbackError(ImportDBError):
    """A failed transaction's rollback failed too, so the connection is in doubt.

    The message names both failures, and the transaction's own is the exception this
    one is raised from. `opus_import.importdb.super.ImportDBSuper.retrying` never runs
    such a transaction again and never treats it as a failure its caller expects.
    """
