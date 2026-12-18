"""The side's import steps a web run takes on the schema it serves, and the promotion.

Each step runs the side's own ``opus_import`` against the served schema and is held to
the rule an import run is (`run_import_step`): emptying the search tables before a
scenario (`reset_search_tables`), and the version row the side's application checks for
(`stamp_schema_version`).

**A promotion** (``bench_web --promotion-carts N``) times the window of a deploy's
promotion: `prepare_promotion` makes a schema to carry sessions and carts over from,
holding N planted cart rows; each run's `time_promotion` times the application's stop,
the side's ``--carry-over-sessions-from`` from that schema, memcached's restart and the
application's start, saving the served schema's own sessions and cart rows before the
window and putting them back after it; `drop_promotion_source` drops the schema once the
command is done. Each function takes the `benchmarks.bench_web.WebBench` whose served
schema, side and servers it works on, and keeps the promotion's state in it.
"""

from __future__ import annotations

import sys
import time
from typing import TYPE_CHECKING, Any

from benchmarks.bench_server import SCHEMA_ROW_READY_STATE, query, restamp_version
from benchmarks.web_requests import WebRunError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from benchmarks.bench_server import MysqlServer
    from benchmarks.bench_web import WebBench
    from benchmarks.sides import Side, Spelling

#: The planted cart rows of one session, in the schema a promotion carries over from.
PROMOTION_CART_ROWS_PER_SESSION = 100

#: What every planted session key begins with.
PROMOTION_SESSION_PREFIX = 'bench-carry-'

#: What the schema a promotion carries over from is named after the served one.
PROMOTION_SOURCE_SUFFIX = '_carry_source'

#: The table that marks a schema as one the harness made to carry over from; a schema of
#: that name without it is never dropped. It holds a row while the served schema's saved
#: rows wait to be put back, and is empty otherwise.
PROMOTION_SOURCE_MARK = 'bench_web_promotion_source'

#: The tables a promotion replaces in the served schema, in the order they are filled.
PROMOTION_TABLES = ('django_session', 'cart')

#: What the served schema's own copy of each of `PROMOTION_TABLES` is saved under, in the
#: schema a promotion carries over from, while a promotion is timed.
PROMOTION_SAVED_PREFIX = 'saved_'


def run_import_step(
    side: Side, arguments: Sequence[str], env: Mapping[str, str], errors_log: Path
) -> None:
    """Run one of the side's import steps against the served schema.

    The step is held to the rule an import run is: it may log an error and still exit
    zero, so ``ERRORS.log`` growing during it fails it too.

    Parameters:
        side: The side whose import runs the step.
        arguments: The step's options, as the side spells them.
        env: The environment, whose ``OPUS_CONFIG`` names the schema.
        errors_log: The ``ERRORS.log`` under that configuration's import log directory.

    Raises:
        WebRunError: If the step exits non-zero or logs an error.
    """
    name = ' '.join(arguments)
    size = errors_log.stat().st_size if errors_log.exists() else 0
    finished = side.run(['-m', 'opus_import', *arguments], env=env)
    if finished.returncode != 0:
        raise WebRunError(f'{name} exited {finished.returncode}:\n{finished.stderr[-4000:]}')
    if errors_log.exists() and errors_log.stat().st_size > size:
        logged = errors_log.read_text(encoding='utf-8', errors='replace')[size:][:4000]
        raise WebRunError(f'{name} logged an error:\n{logged}')


def reset_search_tables(
    side: Side, spelling: Spelling, env: Mapping[str, str], errors_log: Path
) -> None:
    """Empty a schema's search tables with the side's own reset option (`run_import_step`).

    Parameters:
        side: The side whose import runs the reset.
        spelling: The side's spelling of it.
        env: The environment, whose ``OPUS_CONFIG`` names the schema.
        errors_log: The ``ERRORS.log`` under that configuration's import log directory.
    """
    run_import_step(side, [spelling.reset_search_tables], env, errors_log)


def stamp_schema_version(
    server: MysqlServer,
    schema: str,
    side: Side,
    spelling: Spelling,
    env: Mapping[str, str],
    errors_log: Path,
) -> int | None:
    """Give the served schema the version row the side's web application checks for.

    A schema both sides serve carries at most one version, and the two sides expect
    different ones whenever a change raises it, so before a side's server starts the row
    is set to that side's version (`restamp_version`). A schema with no row, which an
    import before the version step built, gets one from the side's own
    ``--write-schema-version``.

    Parameters:
        server: The owned server.
        schema: The schema the side serves.
        side: The side about to serve it.
        spelling: The side's spelling of the version step.
        env: The environment, whose ``OPUS_CONFIG`` names the schema.
        errors_log: The ``ERRORS.log`` under that configuration's import log directory.

    Returns:
        The side's version, or None for a side whose code has none, which checks nothing
        and whose schema is left as it is.

    Raises:
        WebRunError: If the side has a version but no step that writes the row, the step
            fails, or the row's state is not ``ready``, which the harness does not
            change, since only a finished import may set it.
    """
    version = side.schema_version()
    if version is None:
        return None
    state = restamp_version(server, schema, version)
    if state is None:
        if len(spelling.write_schema_version) == 0:
            raise WebRunError(
                f'the side is schema version {version} but its import has no --write-schema-version'
            )
        run_import_step(side, spelling.write_schema_version, env, errors_log)
    elif state != SCHEMA_ROW_READY_STATE:
        raise WebRunError(
            f"schema {schema}'s version row is {state!r}, not {SCHEMA_ROW_READY_STATE!r}: an import or "
            "append to it did not finish, and the side's application would answer every "
            'request 503'
        )
    return version


def prepare_promotion(bench: WebBench, cart_rows: int) -> int:
    """Make the schema a promotion carries sessions and carts over from.

    The schema is named after the served one with `PROMOTION_SOURCE_SUFFIX`. A schema
    of that name left by an earlier run of the harness, which holds the
    `PROMOTION_SOURCE_MARK` table, is dropped first, once any saved rows it holds are
    put back (`drop_leftover_promotion_source`); any other schema of that name is
    refused and left as it is. The schema made holds that mark, empty and
    transactional, ``django_session`` and ``cart`` as the served schema declares them
    (``CREATE TABLE ... LIKE`` copies no foreign key), with `cart_rows` cart rows
    naming the served schema's first observations, `PROMOTION_CART_ROWS_PER_SESSION`
    to an unexpired session, and an empty copy of each of the two tables named with
    `PROMOTION_SAVED_PREFIX`, which `time_promotion` saves the served schema's own
    rows into.

    Parameters:
        bench: The bench, whose served schema, side and servers it works on.
        cart_rows: The cart rows to plant.

    Returns:
        The cart rows planted: fewer than asked when the served schema holds fewer
        observations.

    Raises:
        WebRunError: Naming the schema, if one of its name exists without the mark, or
            holds saved rows that cannot be put back.
    """
    source = f'{bench.schema}{PROMOTION_SOURCE_SUFFIX}'
    served = f'`{bench.schema}`'
    quoted = f'`{source}`'
    drop_leftover_promotion_source(bench, source)
    query(bench.connection, f'CREATE DATABASE {quoted}')
    # Named as soon as it exists, so that a failure below still has it dropped.
    bench.promotion_source = source
    statements = (
        f'CREATE TABLE {quoted}.`{PROMOTION_SOURCE_MARK}` (`id` INT) ENGINE=InnoDB',
        *(
            f'CREATE TABLE {quoted}.`{prefix}{table}` LIKE {served}.`{table}`'
            for table in PROMOTION_TABLES
            for prefix in ('', PROMOTION_SAVED_PREFIX)
        ),
        # The names are the harness's own; the row count is bound.
        f'INSERT INTO {quoted}.cart (session_id, obs_general_id, opus_id, recycled) '  # nosec B608
        f"SELECT CONCAT('{PROMOTION_SESSION_PREFIX}', (ROW_NUMBER() OVER (ORDER BY id) - 1) DIV "
        f'{PROMOTION_CART_ROWS_PER_SESSION}), id, opus_id, 0 FROM {served}.obs_general '
        'ORDER BY id LIMIT %s',
        f'INSERT INTO {quoted}.django_session (session_key, session_data, expire_date) '  # nosec B608
        f"SELECT DISTINCT session_id, '', UTC_TIMESTAMP() + INTERVAL 1 DAY FROM {quoted}.cart",
    )
    for statement in statements:
        query(bench.connection, statement, [cart_rows] if '%s' in statement else [])
    planted = query(bench.connection, f'SELECT COUNT(*) FROM {quoted}.cart')  # nosec B608
    return int(planted[0][0])


def drop_leftover_promotion_source(bench: WebBench, source: str) -> None:
    """Drop a schema an earlier run of the harness made to carry over from.

    When its `PROMOTION_SOURCE_MARK` table holds a row, that run saved the served
    schema's sessions and cart rows and ended before it put them back, so the served
    schema holds the planted rows and the schema the only copy of its own. They are put
    back first (`restore_served_rows`'s transaction), and the schema is dropped only
    once they are.

    Parameters:
        bench: The bench, whose served schema, side and servers it works on.
        source: The schema's name.

    Raises:
        WebRunError: Naming the schema, if it exists without the
            `PROMOTION_SOURCE_MARK` table, so that the harness did not make it, or if
            putting back the rows it saved fails; either way it is left as it is.
    """
    found = query(
        bench.connection,
        'SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s',
        [source],
    )
    if int(found[0][0]) == 0:
        return
    marked = query(
        bench.connection,
        'SELECT COUNT(*) FROM information_schema.TABLES '
        'WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s',
        [source, PROMOTION_SOURCE_MARK],
    )
    if int(marked[0][0]) == 0:
        raise WebRunError(
            f'schema {source} exists and the harness did not make it (it holds no '
            f'{PROMOTION_SOURCE_MARK} table): drop or rename it to time a promotion'
        )
    # The name is the harness's own; the statement carries no values.
    pending = query(
        bench.connection,
        f'SELECT COUNT(*) FROM `{source}`.`{PROMOTION_SOURCE_MARK}`',  # nosec B608
    )
    if int(pending[0][0]) > 0:
        try:
            _restore_rows(bench, source)
        except Exception as err:
            raise WebRunError(
                f'schema {source} holds the sessions and cart rows a promotion saved from '
                f'schema {bench.schema} and did not put back, and putting them back failed '
                f'({err}): copy them from its {PROMOTION_SAVED_PREFIX}* tables into '
                f'{bench.schema}, then drop {source}'
            ) from err
        sys.stdout.write(
            f'put back the sessions and cart rows schema {source} held for schema '
            f'{bench.schema}, saved by a promotion that did not finish\n'
        )
    query(bench.connection, f'DROP DATABASE `{source}`')


def drop_promotion_source(bench: WebBench) -> None:
    """Drop the schema `prepare_promotion` made, if it made one.

    A schema whose saved rows were not put back (``bench.restore_pending``) holds the
    only copy of the served schema's sessions and cart rows, and is kept.

    Parameters:
        bench: The bench, whose served schema, side and servers it works on.

    Raises:
        WebRunError: Naming the schema, when it is kept; the next run that times a
            promotion puts its rows back (`drop_leftover_promotion_source`).
    """
    source = bench.promotion_source
    if source is None:
        return
    if bench.restore_pending:
        raise WebRunError(
            f'schema {source} is kept: it holds the only copy of the sessions and cart '
            f'rows of schema {bench.schema}, which were not put back; the next run with '
            f'--promotion-carts puts them back, or copy them from its '
            f'{PROMOTION_SAVED_PREFIX}* tables'
        )
    query(bench.connection, f'DROP DATABASE IF EXISTS `{source}`')
    bench.promotion_source = None


def time_promotion(bench: WebBench, run: dict[str, Any]) -> None:
    """Time a promotion's window, from the application's stop to its start.

    The window opens as the application is told to stop and closes when it has
    started again, which is when every worker has loaded the application. Between
    the two it holds what ``_promote.sh`` holds there: the side's carry-over from
    ``bench.promotion_source`` into the served schema, then memcached's restart (the
    symlink switch, one rename, is not simulated). ``web.promotion.carry_over_s`` is
    the carry-over alone.

    Before the window opens, the served schema's ``cart`` and ``django_session`` are
    saved into ``bench.promotion_source`` (`save_served_rows`); once it has closed,
    however it closes, a failed step included, they are put back
    (`restore_served_rows`), so the next run and the other side find those tables as
    before. Neither is timed. A save that fails raises before the application is
    stopped, and nothing is put back. A restore that fails leaves
    ``bench.restore_pending`` set, so the source is kept.

    Parameters:
        bench: The bench, whose served schema, side and servers it works on.
        run: The run to record ``web.promotion.window_s`` and
            ``web.promotion.carry_over_s`` into.

    Raises:
        WebRunError: If the carry-over exits non-zero or logs an error.
        ServerError: If memcached or the application does not start again.
    """
    assert bench.promotion_source is not None
    assert bench.spelling.carry_over is not None
    save_served_rows(bench)
    started = time.perf_counter()
    try:
        bench.gunicorn.stop()
        stopped = time.perf_counter()
        run_import_step(
            bench.side,
            [bench.spelling.carry_over, bench.promotion_source],
            bench.env,
            bench.errors_log,
        )
        carried = time.perf_counter()
        bench.memcached.restart()
        bench.gunicorn.start()
        ended = time.perf_counter()
    finally:
        restore_served_rows(bench)
    run['metrics']['web.promotion.carry_over_s'] = carried - stopped
    run['metrics']['web.promotion.window_s'] = ended - started


def save_served_rows(bench: WebBench) -> None:
    """Copy the served schema's sessions and cart rows into ``bench.promotion_source``.

    Each of `PROMOTION_TABLES` replaces the rows of its copy named with
    `PROMOTION_SAVED_PREFIX`, which `prepare_promotion` made, and a row goes into the
    `PROMOTION_SOURCE_MARK` table, in one transaction; ``bench.restore_pending`` is set
    once it has committed.

    Parameters:
        bench: The bench, whose served schema, side and servers it works on.
    """
    source = bench.promotion_source
    assert source is not None
    _replace_rows(
        bench,
        _saved_tables(source),
        _served_tables(bench),
        f'INSERT INTO `{source}`.`{PROMOTION_SOURCE_MARK}` (`id`) VALUES (1)',  # nosec B608
    )
    bench.restore_pending = True


def restore_served_rows(bench: WebBench) -> None:
    """Put back the served schema's sessions and cart rows `save_served_rows` saved.

    The served schema's `PROMOTION_TABLES` are emptied and filled from the saved
    copies, and the `PROMOTION_SOURCE_MARK` table is emptied, in one transaction, so
    their rows are either all put back, with no restore left pending, or left as the
    promotion left them, with the restore still pending; ``bench.restore_pending`` is
    cleared once it has committed.

    Parameters:
        bench: The bench, whose served schema, side and servers it works on.
    """
    assert bench.promotion_source is not None
    _restore_rows(bench, bench.promotion_source)
    bench.restore_pending = False


def _restore_rows(bench: WebBench, source: str) -> None:
    """Put back the served schema's rows a schema saved, and clear its mark's row.

    Parameters:
        bench: The bench, whose served schema, side and servers it works on.
        source: The schema that holds the saved copies.
    """
    _replace_rows(
        bench,
        _served_tables(bench),
        _saved_tables(source),
        f'DELETE FROM `{source}`.`{PROMOTION_SOURCE_MARK}`',  # nosec B608
    )


def _served_tables(bench: WebBench) -> dict[str, str]:
    """Return each of `PROMOTION_TABLES`' qualified name in the bench's served schema."""
    return {table: f'`{bench.schema}`.`{table}`' for table in PROMOTION_TABLES}


def _saved_tables(source: str) -> dict[str, str]:
    """Return the qualified name of each of `PROMOTION_TABLES`' saved copy.

    Parameters:
        source: The schema that holds the saved copies.

    Returns:
        Each table's saved copy, by the table's name.
    """
    return {table: f'`{source}`.`{PROMOTION_SAVED_PREFIX}{table}`' for table in PROMOTION_TABLES}


def _replace_rows(
    bench: WebBench, target: Mapping[str, str], source: Mapping[str, str], mark: str
) -> None:
    """Replace the rows of each of `PROMOTION_TABLES` with another table's, atomically.

    The tables are emptied in the reverse of `PROMOTION_TABLES`' order and filled in
    it, and `mark` runs last, in one transaction that is rolled back if a statement
    fails.

    Parameters:
        bench: The bench, whose served schema, side and servers it works on.
        target: The qualified name of each table whose rows are replaced.
        source: The qualified name of each table its rows are copied from, which has
            the same columns in the same order.
        mark: The statement that records, in the `PROMOTION_SOURCE_MARK` table,
            whether a restore is pending once the rows are replaced.
    """
    # The names are the harness's own; the statements carry no values.
    statements = [
        *(
            f'DELETE FROM {target[table]}'  # nosec B608
            for table in reversed(PROMOTION_TABLES)
        ),
        *(
            f'INSERT INTO {target[table]} SELECT * FROM {source[table]}'  # nosec B608
            for table in PROMOTION_TABLES
        ),
        mark,
    ]
    query(bench.connection, 'START TRANSACTION')
    try:
        for statement in statements:
            query(bench.connection, statement)
    except Exception:
        query(bench.connection, 'ROLLBACK')
        raise
    query(bench.connection, 'COMMIT')
