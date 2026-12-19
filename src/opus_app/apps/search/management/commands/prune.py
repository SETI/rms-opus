"""``opus_manage prune``: remove old searches, expired sessions, and orphaned cart rows.

``search_results`` holds every search's results, so it grows with every new search a
user makes. This command bounds it, and removes, in this order and only as much as it
must:

1. **The results of searches an earlier prune removed,** in chunks. A request that read
   a search just before its row went may still be reading its results, so they are
   left until the next run, by which time any such request has finished.
2. **Searches, least recently used first,** until the searches left hold no more than
   ``--max-rows`` rows of ``search_results``, and in any case every search unused for
   ``--unused-days`` days, so a busy server is pruned harder than a quiet one. For each,
   its hash-keyed cache entry is deleted first and then its ``user_searches`` row, so
   that a request arriving meanwhile registers the search afresh under a new id. A
   search whose results another request is storing right now, or one used since the
   prune read its last use, is left alone.
3. **Expired sessions**, through Django's own ``clearsessions``.
4. **Cart rows whose session no longer exists.**

Every run first reports the table's size and how many searches and rows it is about to
remove; ``--dry-run`` reports that and changes nothing. Ids are never reused within a
schema, so the other cache entries keyed by a removed search's id are unreachable and
age out on their own.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from opus_app.apps.search.views import search_number_cache_key
from opus_app.apps.tools import sql_dialect

if TYPE_CHECKING:
    from argparse import ArgumentParser
    from collections.abc import Sequence

#: How many days a search may go unused before it is pruned, by default.
DEFAULT_UNUSED_DAYS = 30

#: The rows of ``search_results`` one statement deletes.
DELETE_CHUNK_ROWS = 100_000


class StoredSearch(NamedTuple):
    """One ``user_searches`` row, as the pruner chooses among them."""

    search_id: int
    search_hash: bytes
    rows: int
    last_used_at: datetime.datetime


def searches_to_prune(
    searches: Sequence[StoredSearch], max_rows: int, unused_before: datetime.datetime
) -> list[StoredSearch]:
    """Return the searches a prune removes.

    Parameters:
        searches: Every search, least recently used first.
        max_rows: The rows ``search_results`` may hold afterward.
        unused_before: The time before which a search's last use makes it stale.

    Returns:
        The least recently used searches, in order, as far as needed to leave no more
        than `max_rows` rows and no stale search.
    """
    remaining = sum(search.rows for search in searches)
    chosen = []
    for search in searches:
        if remaining <= max_rows and search.last_used_at >= unused_before:
            break
        chosen.append(search)
        remaining -= search.rows
    return chosen


class Command(BaseCommand):
    """Remove old searches, expired sessions, and the cart rows of vanished sessions."""

    help = (
        'Remove the least recently used searches until search_results holds no more '
        'than --max-rows rows and none is unused for --unused-days days, then expired '
        'sessions, then cart rows whose session is gone.'
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        """Declare the command's options.

        Parameters:
            parser: The command's argument parser.
        """
        parser.add_argument(
            '--max-rows',
            type=int,
            default=settings.SEARCH_RESULTS_MAX_ROWS,
            help='The rows search_results may hold afterward '
            '(default [django] search_results_max_rows, %(default)s)',
        )
        parser.add_argument(
            '--unused-days',
            type=int,
            default=DEFAULT_UNUSED_DAYS,
            help='Prune every search unused for this many days (default %(default)s)',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help="Report search_results' size and what a prune would remove; change nothing",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Report the table's size and what a prune removes, then prune unless a dry run.

        Parameters:
            *args: Unused.
            **options: The parsed options.

        Raises:
            CommandError: If ``--max-rows`` is negative or ``--unused-days`` below 1.
        """
        max_rows: int = options['max_rows']
        unused_days: int = options['unused_days']
        if max_rows < 0:
            raise CommandError(f'--max-rows must be at least 0, not {max_rows}')
        if unused_days < 1:
            raise CommandError(f'--unused-days must be at least 1, not {unused_days}')
        unused_before = timezone.now() - datetime.timedelta(days=unused_days)
        searches = _read_searches()
        chosen = searches_to_prune(searches, max_rows, unused_before)
        chosen_rows = sum(search.rows for search in chosen)

        self._report_stats(searches, chosen, chosen_rows)
        if options['dry_run']:
            self.stdout.write('Dry run: nothing was changed')
            return

        orphans = _delete_orphan_results()
        self.stdout.write(f'Removed the results of {orphans} searches an earlier prune removed')
        pruned = skipped = pruned_rows = 0
        for search in chosen:
            if _delete_search(search):
                pruned += 1
                pruned_rows += search.rows
            else:
                skipped += 1
        self.stdout.write(
            f'Pruned {pruned} searches holding {pruned_rows} rows, whose results the next '
            f'prune removes; skipped {skipped} whose results were being stored or that '
            'were used since'
        )

        expired = Session.objects.filter(expire_date__lt=timezone.now()).count()
        call_command('clearsessions')
        self.stdout.write(f'Cleared {expired} expired sessions')

        dialect = sql_dialect.current()
        # The session key and the cart's session ID are columns of different collations.
        same_session = dialect.text_columns_identical('s.session_key', 'c.session_id')
        orphan_carts = dialect.delete_joined(
            'cart',
            f'cart AS c LEFT JOIN django_session AS s ON {same_session}',
            's.session_key IS NULL',
            alias_sql='c',
        )
        with connection.cursor() as cursor:
            cursor.execute(orphan_carts)
            carts = cursor.rowcount
        self.stdout.write(f'Removed {carts} cart rows of sessions that no longer exist')

    def _report_stats(
        self, searches: Sequence[StoredSearch], chosen: Sequence[StoredSearch], chosen_rows: int
    ) -> None:
        """Write the table's size and what this prune removes, before it removes anything.

        Parameters:
            searches: Every search.
            chosen: The searches this prune removes.
            chosen_rows: Their rows.
        """
        with connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) FROM search_results')
            (rows,) = cursor.fetchone()
            cursor.execute('SELECT COUNT(*) FROM user_searches')
            (search_count,) = cursor.fetchone()
            # The table's size on disk, from the server's own statistics.
            cursor.execute(sql_dialect.current().table_size('search_results'))
            data_bytes, index_bytes = cursor.fetchone()
        total_bytes = int(data_bytes) + int(index_bytes)
        held = sum(search.rows for search in searches)
        self.stdout.write(f'search_results rows: {rows}')
        self.stdout.write(f'Rows of searches an earlier prune removed: {rows - held}')
        self.stdout.write(f'Searches: {search_count}')
        self.stdout.write(
            f'search_results bytes: {data_bytes} data, {index_bytes} index, '
            f'{total_bytes / rows if rows else 0:.1f} per row'
        )
        self.stdout.write(f'Searches to prune: {len(chosen)}, holding {chosen_rows} rows')
        self.stdout.write(
            f'Searches to keep: {len(searches) - len(chosen)}, holding {held - chosen_rows} rows'
        )


def _read_searches() -> list[StoredSearch]:
    """Return every search, least recently used first."""
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT id, search_hash, COALESCE(result_count, 0), last_used_at '
            'FROM user_searches ORDER BY last_used_at, id'
        )
        return [
            StoredSearch(int(search_id), bytes(digest), int(rows), _aware(last_used_at))
            for search_id, digest, rows, last_used_at in cursor.fetchall()
        ]


def _aware(value: datetime.datetime) -> datetime.datetime:
    """Return a time a raw cursor read from a datetime column as an aware UTC time.

    The column holds UTC. MySQL's driver returns it with no time zone, which is UTC's;
    PostgreSQL's returns a ``timestamptz`` with its zone, which is converted to UTC.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.UTC)
    return value.astimezone(datetime.UTC)


def _delete_search(search: StoredSearch) -> bool:
    """Remove one search's cache entry and row, leaving its results to the next prune.

    Parameters:
        search: The search, as the prune read it.

    Returns:
        False if a request storing the search's results holds its row, or the search was
        used since the prune read it, either of which leaves it alone.
    """
    with transaction.atomic(), connection.cursor() as cursor:
        # Lock the row and read its last use again. SKIP LOCKED returns no row when a
        # request storing the search's results holds the lock, rather than waiting.
        cursor.execute(
            'SELECT last_used_at FROM user_searches WHERE id = %s FOR UPDATE SKIP LOCKED',
            [search.search_id],
        )
        row = cursor.fetchone()
        if row is None or _aware(row[0]) != search.last_used_at:
            return False
        cache.delete(search_number_cache_key(search.search_hash))
        cursor.execute('DELETE FROM user_searches WHERE id = %s', [search.search_id])
    return True


def _delete_results(search_id: int) -> None:
    """Delete a search's rows of ``search_results``, a chunk per statement."""
    chunk = sql_dialect.current().delete_limited('search_results', 'search_id = %s')
    with connection.cursor() as cursor:
        while True:
            cursor.execute(chunk, [search_id, DELETE_CHUNK_ROWS])
            if cursor.rowcount < DELETE_CHUNK_ROWS:
                return


def _delete_orphan_results() -> int:
    """Delete the results of searches whose ``user_searches`` row is gone.

    It runs before this prune removes any search, so the searches it finds are ones an
    earlier prune removed.

    Returns:
        How many such searches there were.
    """
    with connection.cursor() as cursor:
        # DISTINCT over search_id reads the primary key's first column.
        cursor.execute('SELECT DISTINCT search_id FROM search_results')
        holding = {int(row[0]) for row in cursor.fetchall()}
        cursor.execute('SELECT id FROM user_searches')
        registered = {int(row[0]) for row in cursor.fetchall()}
    orphans = sorted(holding - registered)
    for search_id in orphans:
        _delete_results(search_id)
    return len(orphans)
