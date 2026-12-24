"""A stand-in psycopg connection the PostgreSQL brand's unit tests construct the brand over.

The stand-in records every cursor, statement, fetch, copy, commit and rollback in one
list, in the order they happen, and each statement with its parameters in another; it
answers a query from rows given by the statement's
prefix, gives a statement's row count by its prefix too, and raises psycopg's own errors
for a statement it is told to refuse: always, or as many times as it is given errors for,
one per statement, after which the statement runs. A copy records the bytes psycopg's own
text format writes for each row, with the connection's adapters.

As psycopg's connection does, the stand-in opens a transaction for a statement run outside
autocommit, which a commit or a rollback ends, and refuses to change autocommit while one
is open; a change is recorded as an event. As the server does, it refuses ``VACUUM`` in a
transaction.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import pytest

from opus_import.importdb.postgresql import ImportDBPostgreSQL
from opus_import.importdb.settings import ConnectionSettings

if TYPE_CHECKING:
    from collections.abc import Iterator

psycopg = pytest.importorskip('psycopg')
copy_base = pytest.importorskip('psycopg._copy_base')

#: The query a connection sends for whether its schema exists.
SCHEMA_QUERY = 'SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname = %s)'

#: The schema every stand-in brand opens.
SCHEMA = 'opus_test'

#: The socket descriptor every stand-in connection reports: a number no process holds. A
#: pool worker forked from the test process closes the descriptor of every connection
#: that process still holds, and a stand-in outlives its test until it is collected.
SOCKET_DESCRIPTOR = 2**31 - 1


class Info:
    """A connection's information: the server's version, and the state of its transaction."""

    def __init__(self, version: int, text: str) -> None:
        self.server_version = version
        self.transaction_status = psycopg.pq.TransactionStatus.IDLE
        self._text = text

    def parameter_status(self, name: str) -> str | None:
        return self._text if name == 'server_version' else None


class Copy:
    """A copy in progress, recording each row as psycopg's text format writes it."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn
        self.rows = 0

    def write_row(self, row: Any) -> None:
        formatter = copy_base.TextFormatter(psycopg.adapt.Transformer(self._conn))
        formatter.write_row(row)
        self._conn.events.append(f'write_row {bytes(formatter.end())!r}')
        self.rows += 1


class Cursor:
    """A cursor recording into its connection's event list."""

    def __init__(self, conn: Connection, name: str | None = None) -> None:
        self._conn = conn
        self._name = name
        self._rows: list[tuple[Any, ...]] = []
        self.rowcount = -1

    def __enter__(self) -> Cursor:
        self._conn.events.append('open' if self._name is None else f'open {self._name}')
        return self

    def __exit__(self, *exc: object) -> None:
        self._conn.events.append('close')

    def _refuse(self, cmd: str) -> None:
        for prefix, refusal in self._conn.refusals.items():
            if not cmd.startswith(prefix):
                continue
            if not isinstance(refusal, list):
                self._conn.info.transaction_status = psycopg.pq.TransactionStatus.INERROR
                raise refusal
            if refusal:
                self._conn.info.transaction_status = psycopg.pq.TransactionStatus.INERROR
                raise refusal.pop(0)

    def _count(self, cmd: str, default: int) -> int:
        return next(
            (count for prefix, count in self._conn.rowcounts.items() if cmd.startswith(prefix)),
            default,
        )

    def _begin(self, cmd: str) -> None:
        """Open the transaction psycopg opens outside autocommit, in which no vacuum runs."""
        if self._conn.autocommit:
            return
        if self._conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
            self._conn.info.transaction_status = psycopg.pq.TransactionStatus.INTRANS
        if cmd.startswith('VACUUM'):
            self._conn.info.transaction_status = psycopg.pq.TransactionStatus.INERROR
            raise psycopg.errors.ActiveSqlTransaction(
                'VACUUM cannot run inside a transaction block'
            )

    def execute(self, cmd: str, param_list: Any = None) -> None:
        self._conn.events.append(f'execute {cmd} {param_list}')
        self._conn.executed.append((cmd, param_list))
        self._begin(cmd)
        self._refuse(cmd)
        self._rows = list(
            next(
                (rows for prefix, rows in self._conn.answers.items() if cmd.startswith(prefix)),
                [],
            )
        )
        self.rowcount = self._count(cmd, -1)

    def fetchall(self) -> list[tuple[Any, ...]]:
        self._conn.events.append('fetchall')
        rows, self._rows = self._rows, []
        return rows

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        self._conn.events.append(f'fetchmany {size}')
        rows, self._rows = self._rows[:size], self._rows[size:]
        return rows

    @contextlib.contextmanager
    def copy(self, cmd: str) -> Iterator[Copy]:
        self._conn.events.append(f'copy {cmd}')
        self._begin(cmd)
        self._refuse(cmd)
        copy = Copy(self._conn)
        yield copy
        self._conn.events.append('end copy')
        self.rowcount = self._count(cmd, copy.rows)


class Connection:
    """A psycopg connection's stand-in, answering and refusing statements by prefix.

    A refusal is an error raised for every statement the prefix starts, or a list of
    errors raised one per such statement until the list is empty.
    """

    def __init__(
        self,
        answers: dict[str, list[tuple[Any, ...]]] | None = None,
        refusals: dict[str, BaseException | list[Exception]] | None = None,
        version: int = 160016,
        rowcounts: dict[str, int] | None = None,
    ) -> None:
        self.answers = {SCHEMA_QUERY: [(True,)], **(answers or {})}
        self.refusals = refusals or {}
        self.rowcounts = rowcounts or {}
        # What psycopg's adapters read as their context's connection; a stand-in has none.
        self.connection = None
        self.events: list[str] = []
        # Each statement executed and its parameters, apart, in order.
        self.executed: list[tuple[str, Any]] = []
        self.info = Info(version, f'{version // 10000}.{version % 100}')
        self.adapters = psycopg.adapt.AdaptersMap(psycopg.adapters)
        self.closed = False
        self._autocommit = False

    @property
    def autocommit(self) -> bool:
        return self._autocommit

    @autocommit.setter
    def autocommit(self, value: bool) -> None:
        self.events.append(f'autocommit {value}')
        if self.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            raise psycopg.ProgrammingError("can't change 'autocommit' now")
        self._autocommit = value

    def cursor(self, name: str | None = None) -> Cursor:
        return Cursor(self, name)

    def commit(self) -> None:
        self.events.append('commit')
        self.info.transaction_status = psycopg.pq.TransactionStatus.IDLE

    def rollback(self) -> None:
        self.events.append('rollback')
        self.info.transaction_status = psycopg.pq.TransactionStatus.IDLE

    def close(self) -> None:
        self.events.append('disconnect')
        self.closed = True

    @staticmethod
    def fileno() -> int:
        return SOCKET_DESCRIPTOR

    def clear(self) -> None:
        """Forget every event and statement recorded so far."""
        self.events.clear()
        self.executed.clear()

    def statements(self) -> list[str]:
        """Return every statement executed, its parameters left out, in order."""
        return [cmd for cmd, _params in self.executed]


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
    bulk_load: bool = True,
    logger: Logger | None = None,
) -> tuple[ImportDBPostgreSQL, Connection]:
    """Construct the brand over a stand-in connection, its events cleared."""
    conn = Connection() if conn is None else conn
    monkeypatch.setattr(psycopg, 'connect', Server(conn).connect)
    db = ImportDBPostgreSQL(
        ConnectionSettings('host', 'opus_db', SCHEMA, 'user', 'secret'),
        logger=logger,
        read_only=read_only,
        bulk_load=bulk_load,
    )
    conn.clear()
    return db, conn


def query_events(cmd: str, params: Any = None) -> list[str]:
    """Return the events of one query whose rows are read, outside a transaction."""
    return ['open', f'execute {cmd} {params}', 'fetchall', 'close', 'commit']


def statement_events(cmd: str, params: Any = None) -> list[str]:
    """Return the events of one statement run outside a transaction."""
    return ['open', f'execute {cmd} {params}', 'commit', 'close']
