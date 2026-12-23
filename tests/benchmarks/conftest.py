"""Shared test data for the `benchmarks` tests: a small capture and the probe's script of it.

Also a stand-in PostgreSQL connection that records each statement and answers it from
rules (`RecordingConnection`).
"""

import contextlib
import json
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import psycopg

from benchmarks import query_capture
from benchmarks.brand_copy import VerifiedCopy
from benchmarks.brand_probe import Script, mysql_session_setup, probe_blocks
from benchmarks.brand_probe._script import DEFAULT_SCRATCH_SCHEMA, MYSQL_DIALECT, POSTGRESQL_DIALECT
from benchmarks.pg_dialect import TextProfile

#: The schema the capture's rows are in.
SCHEMA = 'bench_x'

_NOT_TEXT = {'order': 'not_text', 'nullable': False}

#: A text profile of the two tables the capture reads.
PROFILE_JSON = {
    'schema': SCHEMA,
    'tables': {
        't': {'id': _NOT_TEXT, 'n': {'order': 'not_text', 'nullable': True}, 'code': _NOT_TEXT},
        'search_results': {
            'search_id': _NOT_TEXT,
            'sort_order': _NOT_TEXT,
            'obs_general_id': _NOT_TEXT,
        },
    },
}
PROFILE = TextProfile.from_json(json.dumps(PROFILE_JSON))

#: A read carrying an execution-time limit.
HINTED = 'SELECT /*+ MAX_EXECUTION_TIME(500) */ `t`.`id` FROM `t`'

#: A search build.
BUILD = (
    'INSERT INTO `search_results` (`search_id`,`sort_order`,`obs_general_id`) '
    'SELECT 7,ROW_NUMBER() OVER (ORDER BY `t`.`n` ASC,`t`.`id` ASC),`t`.`id` FROM `t`'
)

#: One statement of every kind the probe tells apart, in the first block's order.
STATEMENTS = (
    'SET NAMES utf8mb4',
    'SELECT `t`.`id` FROM `t` ORDER BY `t`.`id` LIMIT 5',
    'SELECT `t`.`id` FROM `t` WHERE `t`.`id` = 1 FOR UPDATE',
    BUILD,
    "INSERT INTO `t` (`id`, `code`) VALUES (1, 'a')",
    'CREATE TEMPORARY TABLE x (id INT)',
    HINTED,
    'set autocommit=0',
    'SET SESSION innodb_lock_wait_timeout = 270',
)

#: The capture: the block of every kind, then a block that only sets the session back.
CAPTURE = [
    query_capture.Block(
        'search.x/count',
        '/api/count.json',
        [query_capture.Statement(1, text) for text in STATEMENTS],
    ),
    query_capture.Block(
        'autocomplete.y/prefix',
        '/api/choices.json',
        [
            query_capture.Statement(2, 'set autocommit=1'),
            query_capture.Statement(2, 'SET SESSION innodb_lock_wait_timeout = 50'),
        ],
    ),
]
BLOCKS = probe_blocks(CAPTURE, PROFILE)
BLOCK = BLOCKS[0]


def probe_script(brand: str) -> Script:
    """Return the script of one brand for the test capture.

    Parameters:
        brand: ``mysql`` or ``postgresql``.

    Returns:
        The script, writing builds into the default scratch schema.
    """
    dialect = MYSQL_DIALECT if brand == 'mysql' else POSTGRESQL_DIALECT
    return Script(dialect, SCHEMA, DEFAULT_SCRATCH_SCHEMA, mysql_session_setup(CAPTURE))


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
        f'{schema}_reload',
        database,
        'C',
        Path('/p.json'),
        'x',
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
