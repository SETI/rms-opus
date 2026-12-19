"""A stand-in psycopg connection the PostgreSQL brand's unit tests construct the brand over.

The stand-in records every cursor, statement, fetch, commit and rollback in one list, in
the order they happen, answers a query from rows given by the statement's prefix, and
raises psycopg's own errors for a statement it is told to refuse: always, or as many
times as it is given errors for, one per statement, after which the statement runs.
"""

from __future__ import annotations

from typing import Any

import pytest

from opus_import.importdb.postgresql import ImportDBPostgreSQL
from opus_import.importdb.settings import ConnectionSettings

psycopg = pytest.importorskip('psycopg')

#: The query a connection sends for whether its schema exists.
SCHEMA_QUERY = 'SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname = %s)'

#: The schema every stand-in brand opens.
SCHEMA = 'opus_test'


class Info:
    """A connection's information: the server's version, as a number and as text."""

    def __init__(self, version: int, text: str) -> None:
        self.server_version = version
        self._text = text

    def parameter_status(self, name: str) -> str | None:
        return self._text if name == 'server_version' else None


class Cursor:
    """A cursor recording into its connection's event list."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> Cursor:
        self._conn.events.append('open')
        return self

    def __exit__(self, *exc: object) -> None:
        self._conn.events.append('close')

    def execute(self, cmd: str, param_list: Any = None) -> None:
        self._conn.events.append(f'execute {cmd} {param_list}')
        for prefix, refusal in self._conn.refusals.items():
            if not cmd.startswith(prefix):
                continue
            if not isinstance(refusal, list):
                raise refusal
            if refusal:
                raise refusal.pop(0)
        self._rows = next(
            (rows for prefix, rows in self._conn.answers.items() if cmd.startswith(prefix)), []
        )

    def fetchall(self) -> list[tuple[Any, ...]]:
        self._conn.events.append('fetchall')
        return self._rows


class Connection:
    """A psycopg connection's stand-in, answering and refusing statements by prefix.

    A refusal is an error raised for every statement the prefix starts, or a list of
    errors raised one per such statement until the list is empty.
    """

    def __init__(
        self,
        answers: dict[str, list[tuple[Any, ...]]] | None = None,
        refusals: dict[str, Exception | list[Exception]] | None = None,
        version: int = 160016,
    ) -> None:
        self.answers = {SCHEMA_QUERY: [(True,)], **(answers or {})}
        self.refusals = refusals or {}
        self.events: list[str] = []
        self.info = Info(version, f'{version // 10000}.{version % 100}')
        self.adapters = psycopg.adapt.AdaptersMap(psycopg.adapters)
        self.closed = False

    def cursor(self) -> Cursor:
        return Cursor(self)

    def commit(self) -> None:
        self.events.append('commit')

    def rollback(self) -> None:
        self.events.append('rollback')

    def close(self) -> None:
        self.events.append('disconnect')
        self.closed = True

    @staticmethod
    def fileno() -> int:
        return 7

    def statements(self) -> list[str]:
        """Return every statement executed, its parameters left out, in order."""
        return [
            event.removeprefix('execute ').rsplit(' ', 1)[0]
            for event in self.events
            if event.startswith('execute ')
        ]


class Logger:
    """A logger keeping every message by level."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def log(self, level: str, message: str) -> None:
        self.messages.append((level, message))


class Server:
    """What `psycopg.connect` is replaced with: it hands out stand-in connections."""

    def __init__(self, *conns: Connection) -> None:
        self._conns = list(conns)
        self.calls: list[dict[str, Any]] = []

    def connect(self, **kwargs: Any) -> Connection:
        self.calls.append(kwargs)
        return self._conns.pop(0)


def open_brand(
    monkeypatch: pytest.MonkeyPatch,
    conn: Connection | None = None,
    *,
    read_only: bool = False,
    logger: Logger | None = None,
) -> tuple[ImportDBPostgreSQL, Connection]:
    """Construct the brand over a stand-in connection, its events cleared."""
    conn = Connection() if conn is None else conn
    monkeypatch.setattr(psycopg, 'connect', Server(conn).connect)
    db = ImportDBPostgreSQL(
        ConnectionSettings('host', 'opus_db', SCHEMA, 'user', 'secret'),
        logger=logger,
        read_only=read_only,
    )
    conn.events.clear()
    return db, conn


def query_events(cmd: str, params: Any = None) -> list[str]:
    """Return the events of one query whose rows are read, outside a transaction."""
    return ['open', f'execute {cmd} {params}', 'fetchall', 'close', 'commit']


def statement_events(cmd: str, params: Any = None) -> list[str]:
    """Return the events of one statement run outside a transaction."""
    return ['open', f'execute {cmd} {params}', 'commit', 'close']
