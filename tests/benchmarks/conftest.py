"""Shared test data for the `benchmarks` tests: a verified copy as a run reads it, and a
stand-in PostgreSQL connection that records each statement and answers it from rules
(`RecordingConnection`).
"""

import contextlib
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import psycopg

from benchmarks.brand_copy import VerifiedCopy


def verified_copy(
    schema: str,
    loads: dict[str, Any] | None = None,
    *,
    data_directory: str = '/pg/data',
    database: str = 'opus_probe',
) -> VerifiedCopy:
    """Return a clean verification of a copy of a schema, as `read_verified_copy` returns it.

    Parameters:
        schema: The copied schema.
        loads: The completion records it recorded, by copy; one load of dump ``a`` of
            each when None.
        data_directory: The PostgreSQL server it was verified on.
        database: The PostgreSQL database verified.

    Returns:
        The verified copy, of dump directory ``/dump``.
    """
    load = {'dump': 'a', 'finished': '2026-12-18T20:00:00+00:00'}
    return VerifiedCopy(
        Path('/dump'),
        schema,
        database,
        {'reload': load, 'postgresql': load} if loads is None else loads,
        Path(data_directory),
    )


class RuleCursor:
    """The answer to one statement: its rows, or none for a statement returning none."""

    def __init__(self, rows: list[tuple[Any, ...]] | None) -> None:
        self.description = None if rows is None else [('column',)]
        self.rows = rows or []

    def fetchall(self) -> list[tuple[Any, ...]]:
        """Return every row."""
        return self.rows

    def fetchone(self) -> tuple[Any, ...] | None:
        """Return the first row, or None for none."""
        return self.rows[0] if len(self.rows) > 0 else None


class RecordingConnection:
    """Records each statement, answering from rules; ``BEGIN`` and ``COMMIT`` mark a transaction.

    Attributes:
        rules: Each rule's text, found in a statement, and the rows it answers; the first
            rule a statement holds answers it, and a statement none holds returns no rows.
        failing: Text whose statement raises `psycopg.Error` once recorded, or None.
        statements: Each statement as executed, with ``BEGIN``, ``COMMIT`` and
            ``ROLLBACK`` around a transaction's.
        parameters: Each statement's parameters, in the same order.
    """

    def __init__(
        self,
        rules: Sequence[tuple[str, list[tuple[Any, ...]]]] = (),
        failing: str | None = None,
    ) -> None:
        self.rules = list(rules)
        self.failing = failing
        self.statements: list[str] = []
        self.parameters: list[Sequence[Any]] = []

    def execute(self, statement: str, parameters: Sequence[Any] = ()) -> RuleCursor:
        """Record a statement and answer it from the first rule it holds."""
        self.statements.append(statement)
        self.parameters.append(parameters)
        if self.failing is not None and self.failing in statement:
            raise psycopg.Error(f'failed: {statement}')
        for text, rows in self.rules:
            if text in statement:
                return RuleCursor(rows)
        return RuleCursor(None)

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        """Mark a transaction's statements with ``BEGIN`` and ``COMMIT`` or ``ROLLBACK``."""
        self.statements.append('BEGIN')
        try:
            yield
        except BaseException:
            self.statements.append('ROLLBACK')
            raise
        self.statements.append('COMMIT')


def connect_rules(rules: Sequence[tuple[str, list[tuple[Any, ...]]]], **kwargs: Any) -> Any:
    """Return a `RecordingConnection`, typed as anything, so it stands in for psycopg's.

    Parameters:
        rules: As `RecordingConnection` takes them.
        **kwargs: ``failing``, as `RecordingConnection` takes it.

    Returns:
        The connection.
    """
    return RecordingConnection(rules, **kwargs)
