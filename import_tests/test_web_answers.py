"""The web application's answers on the imported fixture, the same on either brand.

Every statement whose text depends on the brand is rendered by the application's dialect
layer, and the unit suite pins that text without a server. Here the statements run: the
application serves a copy of the main run's schema, and `import_tests.tools.web_requests`
lists the requests made of it, chosen to reach every method of the dialect that renders a
statement through the public API and the ``prune`` command. All of them are made in one
process (`import_tests.tools.web_answers.serve`), in order, and each answer is compared
with the one recorded in ``import_tests/goldens/web_answers.json``, which both brands must
give.

Where the brands answer differently by design the request says why
(`import_tests.tools.web_requests.WebRequest.brands_differ`), and each brand's own answer
is recorded and compared; the checks below keep each such exception justified and real.
``python -m import_tests.tools.make_web_goldens`` records the answers, on MySQL first and
then on PostgreSQL.
"""

from __future__ import annotations

import difflib
import json
from typing import TYPE_CHECKING, Any

import pytest

from import_tests.tools import build_run, web_answers
from import_tests.tools.web_requests import REQUESTS
from opus_config import DATABASE_BRANDS

if TYPE_CHECKING:
    from import_tests.tools.build_run import ImportRun
    from import_tests.tools.golden_io import DatabaseCredentials
    from import_tests.tools.web_answers import Served

#: The case the copy of the main run's schema is named for.
WEB_CASE = 'web'

#: The steps by name, read at collection time so that each one is its own test.
REQUESTS_BY_NAME = {request.name: request for request in REQUESTS}

#: How many lines of an answer's difference, and of the statements its step sent, a failure
#: prints.
REPORT_LINE_LIMIT = 80


@pytest.fixture(scope='module')
def served(
    main_run: ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
    tmp_path_factory: pytest.TempPathFactory,
) -> Served:
    """Make every request of the application serving a copy of the main run's schema.

    The requests store searches and carts, so they are made of a copy, which leaves the
    main run's schema as the goldens of the other modules describe it.

    Returns:
        The answers and the statements, by step name.
    """
    copy = build_run.copy_run_schema(main_run, db_credentials, created_schemas, WEB_CASE)
    return web_answers.serve(copy.paths.config_file, tmp_path_factory.mktemp(WEB_CASE))


@pytest.fixture(scope='module')
def goldens() -> dict[str, Any]:
    """Return the recorded answers."""
    return web_answers.read_goldens()


def _lines(value: Any) -> list[str]:
    """Return an answer as the lines of its indented JSON.

    Parameters:
        value: The answer.

    Returns:
        Its lines.
    """
    return json.dumps(value, indent=1, ensure_ascii=False).splitlines()


def _report(name: str, expected: Any, actual: Any, statements: list[str]) -> str:
    """Return how an answer differs from the recorded one, and what its step sent.

    Parameters:
        name: The step.
        expected: The recorded answer.
        actual: The answer.
        statements: The statements the step sent.

    Returns:
        A unified difference and the statements, each cut to `REPORT_LINE_LIMIT` lines.
    """
    difference = list(
        difflib.unified_diff(
            _lines(expected), _lines(actual), f'golden/{name}', f'run/{name}', lineterm=''
        )
    )
    return '\n'.join(
        [
            *difference[:REPORT_LINE_LIMIT],
            f'statements the step sent ({len(statements)}):',
            *statements[:REPORT_LINE_LIMIT],
        ]
    )


def test_every_request_has_a_recorded_answer(goldens: dict[str, Any]) -> None:
    """The recorded answers name exactly the requests the suite makes, in its order."""
    assert list(goldens) == list(REQUESTS_BY_NAME)


def test_request_names_are_unique() -> None:
    """No two steps share a name, which would let one hide the other's answer."""
    assert len(REQUESTS_BY_NAME) == len(REQUESTS)


@pytest.mark.parametrize(
    'name', [request.name for request in REQUESTS if request.brands_differ is not None]
)
def test_a_brand_difference_is_one_the_brands_show(name: str, goldens: dict[str, Any]) -> None:
    """A step excused from the common answer has an answer for each brand, and they differ.

    An excuse whose brands answer alike is a claim about the application that has stopped
    being true, and would go on excusing whatever difference later took its place.
    """
    recorded = goldens[name]
    assert sorted(recorded) == sorted(DATABASE_BRANDS)
    assert len({json.dumps(answer, sort_keys=True) for answer in recorded.values()}) == len(
        DATABASE_BRANDS
    )


def test_every_brand_difference_gives_a_reason() -> None:
    """Each step excused from the common answer says why, in the request list."""
    unexplained = [
        request.name
        for request in REQUESTS
        if request.brands_differ is not None and len(request.brands_differ.strip()) == 0
    ]
    assert unexplained == []


@pytest.mark.parametrize('name', list(REQUESTS_BY_NAME))
def test_request_is_answered_as_recorded(
    name: str, served: Served, goldens: dict[str, Any], db_credentials: DatabaseCredentials
) -> None:
    """One step's answer is the one recorded for it, the brand's own where they differ.

    The comparison is of the whole answer: the status, the body and every message the
    application logged at ``ERROR`` or above while making it.
    """
    request = REQUESTS_BY_NAME[name]
    expected = web_answers.expected_answer(goldens, request, db_credentials.brand)
    actual = served.answers[name]
    difference = (
        None
        if web_answers.same_answer(actual, expected)
        else _report(name, expected, actual, served.statements[name])
    )
    assert difference is None, difference
