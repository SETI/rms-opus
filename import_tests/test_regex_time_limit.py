"""A search holding a regular expression, within its time limit and beyond it, on the server.

The application serves a copy of the main run's schema, and the requests are made in one
process, in order (`import_tests.tools.web_answers.serve`). On PostgreSQL the statement that
stores a regular-expression search's results runs under ``statement_timeout``
(``settings.SEARCH_REGEX_TIME_LIMIT``). A statement is made to outrun that limit the way the
web answers suite makes the string choices' outrun theirs: another session holds a lock no
read of the searched table can share, so the statement waits until its limit stops it. That
search is answered as any search whose results could not be stored, and is built by the
next request for it. A search holding no regular expression waits on the same lock for the
build's lock wait instead, which shows its statement carries no such limit.

On MySQL the limit sends nothing, and each match is stopped by the server's
``regexp_time_limit``, which no request can make run out without a pattern written to be
slow; a build waiting on a locked table there waits for the server's own lock wait. So the
steps that outrun a limit are PostgreSQL's alone, and both brands answer the search within
its limit alike.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import pytest

from import_tests.tools import build_run, web_answers
from import_tests.tools.web_requests import WebRequest

if TYPE_CHECKING:
    from import_tests.tools.build_run import ImportRun
    from import_tests.tools.golden_io import DatabaseCredentials
    from import_tests.tools.web_answers import Served

#: The case the copy of the main run's schema is named for.
REGEX_CASE = 'regex_limit'

#: The path every step asks: a search's result count, which builds its results.
_COUNT_PATH = '/api/meta/result_count.json'

#: The time limit, in milliseconds, of the steps whose statements wait on a locked table.
_SHORT_LIMIT_MS = 100

#: The time limit, in milliseconds, of the step that is answered within it.
_AMPLE_LIMIT_MS = 10_000

#: The table the locked steps lock: the one holding the searched field, ``note``.
_LOCKED_TABLE = 'obs_pds'

#: How many observations each regular-expression search below finds in the fixture.
_REGEX_COUNT = 9


def _count_url(params: dict[str, str]) -> str:
    """Return a result count request for a search.

    Parameters:
        params: The search's parameters, in order.

    Returns:
        The request's path and encoded query.
    """
    return f'{_COUNT_PATH}?{urlencode(params)}'


#: A look-behind search, answered within its limit.
_WITHIN_SEARCH = _count_url({'note': '(?<=quality )poor', 'qtype-note': 'regex'})

#: A look-ahead search, which first outruns its limit and is then built.
_OUTRUN_SEARCH = _count_url({'note': 'data(?= QUALITY f)', 'qtype-note': 'regex'})

#: A search holding no regular expression.
_PLAIN_SEARCH = _count_url({'note': 'quality poor'})

#: The answer to a search whose results could not be stored.
_FAILED_BUILD = {
    'status': 500,
    'body': f'<div id="info">Internal database error for {_COUNT_PATH}</div>',
}

#: The step answered within its limit, on either brand.
WITHIN = WebRequest(
    'regex_within_limit', _WITHIN_SEARCH, settings={'SEARCH_REGEX_TIME_LIMIT': _AMPLE_LIMIT_MS}
)

#: The steps that outrun a limit, PostgreSQL's alone, in the order they are made.
OUTRUN = WebRequest(
    'regex_out_of_time',
    _OUTRUN_SEARCH,
    action='get_while_table_locked',
    settings={'SEARCH_REGEX_TIME_LIMIT': _SHORT_LIMIT_MS},
    options={'table': _LOCKED_TABLE},
)
AFTER_OUTRUN = WebRequest('regex_after_out_of_time', _OUTRUN_SEARCH)
PLAIN_LOCKED = WebRequest(
    'plain_while_locked',
    _PLAIN_SEARCH,
    action='get_while_table_locked',
    settings={'SEARCH_REGEX_TIME_LIMIT': _SHORT_LIMIT_MS, 'SEARCH_BUILD_TIMEOUT': 1},
    options={'table': _LOCKED_TABLE},
)

#: The brand whose steps outrun a limit.
POSTGRESQL = 'PostgreSQL'

#: The start of the statement that sets PostgreSQL's time limit for a transaction.
_SET_TIME_LIMIT = 'SET LOCAL statement_timeout'


@pytest.fixture(scope='module')
def served(
    main_run: ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
    tmp_path_factory: pytest.TempPathFactory,
) -> Served:
    """Make the brand's steps of the application serving a copy of the main run's schema.

    Returns:
        The answers and the statements, by step name.
    """
    copy = build_run.copy_run_schema(main_run, db_credentials, created_schemas, REGEX_CASE)
    steps = [WITHIN]
    if db_credentials.brand == POSTGRESQL:
        steps += [OUTRUN, AFTER_OUTRUN, PLAIN_LOCKED]
    return web_answers.serve(
        copy.paths.config_file, tmp_path_factory.mktemp(REGEX_CASE), requests=steps
    )


@pytest.fixture
def postgresql(db_credentials: DatabaseCredentials) -> None:
    """Skip a test of the steps that outrun a limit on any brand but PostgreSQL."""
    if db_credentials.brand != POSTGRESQL:
        pytest.skip(
            'MySQL stops a match at its regexp_time_limit, which no request can make run '
            'out without a pattern written to be slow'
        )


def _count_answer(count: int) -> dict[str, Any]:
    """Return the answer to a result count request that stored its search's results."""
    return {'status': 200, 'body': {'data': [{'result_count': count}]}, 'errors': []}


def _statements_setting_a_time_limit(served: Served, name: str) -> list[str]:
    """Return the statements a step sent that set ``statement_timeout`` for a transaction."""
    return [sql for sql in served.statements[name] if sql.startswith(_SET_TIME_LIMIT)]


def test_a_regex_search_within_its_limit_is_answered(served: Served) -> None:
    """The search's results are stored and counted, on either brand."""
    assert served.answers[WITHIN.name] == _count_answer(_REGEX_COUNT)


def test_only_postgresql_sets_a_time_limit_for_a_regex_search(
    served: Served, db_credentials: DatabaseCredentials
) -> None:
    """On MySQL the limit sends nothing; on PostgreSQL the check and the build each set it."""
    expected = (
        [f'{_SET_TIME_LIMIT} = {_AMPLE_LIMIT_MS} -- None'] * 2
        if db_credentials.brand == POSTGRESQL
        else []
    )
    assert _statements_setting_a_time_limit(served, WITHIN.name) == expected


@pytest.mark.usefixtures('postgresql')
def test_a_regex_search_out_of_time_is_a_failed_build(served: Served) -> None:
    """The statement waiting on the lock is stopped at the limit, logged in one line, and
    answered as any search whose results could not be stored."""
    answer = served.answers[OUTRUN.name]
    assert {key: answer[key] for key in ('status', 'body')} == _FAILED_BUILD
    assert len(answer['errors']) == 2
    assert re.fullmatch(
        rf'_build_search_results: search \d+ ran out of its {_SHORT_LIMIT_MS} ms'
        ' for a regular expression',
        answer['errors'][0],
    )
    assert answer['errors'][1].startswith(
        'get_result_count_helper: Could not build the search results for request'
    )


@pytest.mark.usefixtures('postgresql')
def test_a_regex_search_out_of_time_is_built_by_the_next_request(served: Served) -> None:
    """Nothing of the stopped build was kept, and its row lock went with its transaction."""
    assert served.answers[AFTER_OUTRUN.name] == _count_answer(_REGEX_COUNT)


@pytest.mark.usefixtures('postgresql')
def test_a_search_without_a_regex_waits_for_the_lock_wait_instead(served: Served) -> None:
    """The plain search's statement sets no time limit, so it waits on the locked table
    until the build's lock wait gives up."""
    answer = served.answers[PLAIN_LOCKED.name]
    assert {key: answer[key] for key in ('status', 'body')} == _FAILED_BUILD
    assert re.fullmatch(
        r'_build_search_results: timed out after 1 s waiting for another build of search \d+',
        answer['errors'][0],
    )
    assert _statements_setting_a_time_limit(served, PLAIN_LOCKED.name) == []
