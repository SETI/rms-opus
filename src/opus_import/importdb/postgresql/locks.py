"""The PostgreSQL brand's named locks: session advisory locks keyed from the lock's name.

A named lock (`opus_import.importdb.lock_name`) is a session-level advisory lock on a
64-bit key, the first 64 bits of the SHA-1 digest the name ends in
(`advisory_lock_key`). It behaves as every caller relies on a named lock to behave on
either brand, MySQL's being ``GET_LOCK``'s: it belongs to the connection, not to a
transaction, so a commit or a rollback leaves it held; the server frees it when the
connection ends, however the process holding it ends; one connection may take it again,
and then frees it as many times; and a wait for it takes part in the server's deadlock
detection. The lock is the database's, where ``GET_LOCK``'s is the server's: two
databases on one server hold separate locks of one name.

A wait for a lock (`PostgreSQLLocks._wait_for_named_lock`) lifts the session's
``lock_timeout``, which would otherwise end it after 50 seconds
(`opus_import.importdb.postgresql.connection.LOCK_TIMEOUT_MS`), for the wait alone. Who
holds a lock is read from ``pg_locks``, which shows a 64-bit key as its high half in
``classid`` and its low half in ``objid``, with ``objsubid`` 1; the holder's id is its
backend's process id, which ``pg_terminate_backend`` takes. On MySQL the holder's id is
a connection id, which ``KILL`` takes.
"""

from __future__ import annotations

import re

from opus_import.importdb.postgresql.catalog import PostgreSQLCatalog

#: How many hexadecimal digits of a lock name's digest a key is read from, 64 bits.
LOCK_KEY_DIGITS = 16

#: The end of every name `opus_import.importdb.lock_name` gives: a colon and the 40
#: hexadecimal digits of a SHA-1 digest.
_LOCK_NAME_DIGEST = re.compile(r':(?P<digest>[0-9a-f]{40})\Z')

#: The condition on ``pg_locks`` for the lock of a key, granted, in this database; the
#: parameter is the key.
_GRANTED_LOCK = (
    "locktype = 'advisory' "
    'AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) '
    'AND objsubid = 1 AND ((classid::bigint << 32) | objid::bigint) = %s::bigint AND granted'
)

#: The query for the process id of the connection holding a lock; no row when it is free.
HOLDER_QUERY = 'SELECT pid FROM pg_locks WHERE ' + _GRANTED_LOCK  # nosec B608 - constants only

#: The query for whether this connection holds a lock.
HOLDS_QUERY = (
    'SELECT EXISTS (SELECT FROM pg_locks WHERE '  # nosec B608 - constants only
    + _GRANTED_LOCK
    + ' AND pid = pg_backend_pid())'
)

#: The query for the session's ``lock_timeout``, read before a wait or a vacuum lifts it.
LOCK_TIMEOUT_QUERY = "SELECT current_setting('lock_timeout')"

#: The statement that gives ``lock_timeout`` a value until the transaction ends.
LOCAL_LOCK_TIMEOUT_STATEMENT = "SELECT set_config('lock_timeout', %s, true)"

#: ``lock_timeout``'s value that sets no limit.
NO_LOCK_TIMEOUT = '0'


def advisory_lock_key(name: str) -> int:
    """Return the key of the advisory lock a named lock is.

    Parameters:
        name: The lock's name, from `opus_import.importdb.lock_name`, which ends in a
            colon and the 40 hexadecimal digits of a SHA-1 digest.

    Returns:
        The digest's first `LOCK_KEY_DIGITS` digits, read as a signed 64-bit integer
        (two's complement), which is what ``pg_advisory_lock(bigint)`` takes.

    Raises:
        ValueError: If the name does not end as `opus_import.importdb.lock_name`'s do.
    """
    match = _LOCK_NAME_DIGEST.search(name)
    if match is None:
        raise ValueError(f'{name!r} is not a lock name from opus_import.importdb.lock_name')
    key = int(match['digest'][:LOCK_KEY_DIGITS], 16)
    bits = LOCK_KEY_DIGITS * 4
    return key - (1 << bits) if key >= 1 << (bits - 1) else key


class PostgreSQLLocks(PostgreSQLCatalog):
    """Named locks as session-level advisory locks."""

    def _wait_for_named_lock(self, name: str) -> None:
        """Take the lock with ``pg_advisory_lock``, which waits as long as it takes.

        ``lock_timeout`` is set to no limit for the wait alone, transaction-locally, and
        set back to what it was once the lock is granted, so that a wait inside a caller's
        transaction leaves the rest of the transaction its limit.

        Parameters:
            name: The lock's name.

        Raises:
            ImportDBError: If the server does not grant the lock, such as when the wait
                is a deadlock, logged.
            ValueError: If the name does not end as `opus_import.importdb.lock_name`'s do.
        """
        key = advisory_lock_key(name)
        with (
            self._statements(f'The server did not grant the lock "{name}"'),
            self.conn.cursor() as cur,
        ):
            self._execute(LOCK_TIMEOUT_QUERY, cur=cur)
            previous = cur.fetchall()[0][0]
            self._execute(LOCAL_LOCK_TIMEOUT_STATEMENT, [NO_LOCK_TIMEOUT], cur=cur)
            self._execute('SELECT pg_advisory_lock(%s::bigint)', [key], cur=cur)
            self._execute(LOCAL_LOCK_TIMEOUT_STATEMENT, [previous], cur=cur)

    def _free_named_lock(self, name: str) -> None:
        """Free a lock `_wait_for_named_lock` took, with ``pg_advisory_unlock``.

        A transaction the server has aborted is rolled back first
        (`_end_aborted_transaction`), so the lock is freed whatever state the body left
        the connection's transaction in.

        Parameters:
            name: The lock's name.

        Raises:
            ImportDBError: If the server rejects the query.
        """
        self._unlock(name, 'named_lock')

    def _unlock(self, name: str, func_name: str) -> None:
        """Free one hold of a lock with ``pg_advisory_unlock``, ending an aborted transaction first.

        Parameters:
            name: The lock's name.
            func_name: The calling method's name, for the failure message.

        Raises:
            ImportDBError: If the server rejects the rollback or the query.
            ValueError: If the name does not end as `opus_import.importdb.lock_name`'s do.
        """
        key = advisory_lock_key(name)
        self._end_aborted_transaction()
        self._execute_and_fetchall('SELECT pg_advisory_unlock(%s::bigint)', func_name, [key])

    def try_named_lock(self, name: str) -> bool:
        """Take the lock with ``pg_try_advisory_lock``, which does not wait.

        Parameters:
            name: The lock's name.

        Returns:
            True if the lock was granted.

        Raises:
            ImportDBError: If the server rejects the query.
            ValueError: If the name does not end as `opus_import.importdb.lock_name`'s do.
        """
        granted = self._execute_and_fetchall(
            'SELECT pg_try_advisory_lock(%s::bigint)', 'try_named_lock', [advisory_lock_key(name)]
        )
        return bool(granted) and granted[0][0] is True

    def release_named_lock(self, name: str) -> None:
        """Free a lock `try_named_lock` took on this connection, with ``pg_advisory_unlock``.

        A transaction the server has aborted is rolled back first
        (`_end_aborted_transaction`): the lock is the session's, and is freed whatever
        state the connection's transaction is in.

        Parameters:
            name: The lock's name.

        Raises:
            ImportDBError: If the server rejects the rollback or the query.
            ValueError: If the name does not end as `opus_import.importdb.lock_name`'s do.
        """
        self._unlock(name, 'release_named_lock')

    def holds_named_lock(self, name: str) -> bool:
        """Return whether ``pg_locks`` shows the lock granted to this connection's backend.

        A transaction the server has aborted is rolled back first
        (`_end_aborted_transaction`), so the answer does not depend on the state of the
        connection's transaction.

        Parameters:
            name: The lock's name.

        Returns:
            True if this connection holds the lock; False if it is free or another
            connection holds it.

        Raises:
            ImportDBError: If the query fails, as it does once the connection is gone.
            ValueError: If the name does not end as `opus_import.importdb.lock_name`'s do.
        """
        key = advisory_lock_key(name)
        self._end_aborted_transaction()
        held = self._execute_and_fetchall(HOLDS_QUERY, 'holds_named_lock', [key])
        return bool(held) and held[0][0] is True

    def named_lock_holder(self, name: str) -> int | None:
        """Return the process id of the backend holding the lock, or None when it is free.

        Parameters:
            name: The lock's name.

        Returns:
            The id, which ``pg_terminate_backend`` takes; None when no connection holds the
            lock, which it does not once its holder's connection has ended.

        Raises:
            ImportDBError: If the server rejects the query.
            ValueError: If the name does not end as `opus_import.importdb.lock_name`'s do.
        """
        holder = self._execute_and_fetchall(
            HOLDER_QUERY, 'named_lock_holder', [advisory_lock_key(name)]
        )
        return int(holder[0][0]) if holder else None
