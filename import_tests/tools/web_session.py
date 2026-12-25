"""Make the web answers suite's requests of the application in one process, and record them.

`import_tests.tools.web_answers` runs `serve` in ``opus_manage shell`` under a run's
configuration, so the application reads the run's schema on the run's database brand, with
the cache that configuration gives it: nothing answers on the memcached port it names, so
the settings fall back to the local-memory cache, as in CI. Each request goes through
Django's test client, which takes it through the URL routing, the middleware and the view as
a server would, and every statement goes to the server.

The steps (`import_tests.tools.web_requests.WebRequest.as_step`) are made in order, so a
step sees what the steps before it stored: a search's rows in the cache tables, a cart.
Each step's answer is its status and body, or its report, together with the messages the
application logged at ``ERROR`` or above while it ran. The statements each step sent are
recorded beside its answer and are not part of it; a failed comparison prints them.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.db import connection, connections
from django.test import Client, override_settings
from django.test.client import RequestFactory

from opus_app.apps.search import views as search_views
from opus_app.apps.search.views import set_user_search_number, url_to_search_params
from opus_import.schema_version import SCHEMA_VERSION_TABLE

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.db.backends.base.base import BaseDatabaseWrapper

#: The prefix of the names of the loggers the application's modules write to.
APPLICATION_LOGGER = 'opus_app'

#: The name the version table takes while a ``get_without_version_table`` step runs.
HIDDEN_VERSION_TABLE = f'{SCHEMA_VERSION_TABLE}_hidden'

#: The first words of the line of ``prune``'s report giving the table's size on disk,
#: which is the brand's storage rather than anything the prune did, and is left out.
PRUNE_SIZE_LINE_PREFIX = 'search_results bytes:'

#: How each brand, by Django's vendor name, locks a table so that no other session can read
#: it: until the transaction ends on PostgreSQL, and until the session ends on MySQL.
TABLE_LOCKS = {
    'mysql': 'LOCK TABLES {table} WRITE',
    'postgresql': 'LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE',
}

#: The tables whose rows a ``count_rows`` step counts.
COUNTED_TABLES = ('user_searches', 'search_results', 'cart')

#: What each action does: what `_make_step` calls with the step's client and request.
ACTIONS = (
    'get',
    'get_archive',
    'get_while_search_locked',
    'get_while_table_locked',
    'get_without_version_table',
    'prune',
    'count_rows',
)


class _ErrorRecorder(logging.Handler):
    """Keeps the message of every record the application logs at ``ERROR`` or above."""

    def __init__(self) -> None:
        """Start with no messages."""
        super().__init__(level=logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the record's message if one of the application's modules logged it.

        Parameters:
            record: The record.
        """
        if record.name.startswith(APPLICATION_LOGGER):
            self.messages.append(record.getMessage())


class _StatementRecorder:
    """An execute wrapper that keeps the text of every statement it sends on unchanged."""

    def __init__(self) -> None:
        """Start with no statements."""
        self.statements: list[str] = []

    def __call__(self, execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        """Keep a statement and its parameters as text, and send the statement on.

        Parameters:
            execute: What sends the statement.
            sql: The statement.
            params: Its parameters.
            many: Whether it is sent once for each set of parameters.
            context: Django's context of the call.

        Returns:
            What sending it returned.
        """
        self.statements.append(f'{sql} -- {params!r}')
        return execute(sql, params, many, context)


def _archive_members(archive: io.BytesIO | Path) -> dict[str, str]:
    """Return every member of a zip archive as text, by name.

    Parameters:
        archive: The archive's bytes, or its file.

    Returns:
        Each member's decoded contents, by its name.
    """
    with zipfile.ZipFile(archive) as opened:
        return {name: opened.read(name).decode() for name in sorted(opened.namelist())}


def _decoded_body(content_type: str, content: bytes) -> Any:
    """Return a response's body in the form its content type gives it.

    Parameters:
        content_type: The response's ``Content-Type``.
        content: Its body.

    Returns:
        A JSON body parsed, a zip archive's members (`_archive_members`), and any other
        body as its text.
    """
    if content_type.startswith('application/json'):
        return json.loads(content)
    if content_type.startswith('application/zip'):
        return _archive_members(io.BytesIO(content))
    return content.decode()


def _get(client: Client, url: str) -> dict[str, Any]:
    """Make one GET request and return its status and body.

    Parameters:
        client: The client, which holds its session's cookie.
        url: The request's path and query.

    Returns:
        The status and the decoded body, or, when the view raised, the exception.
    """
    try:
        response = client.get(url)
    except Exception as exc:  # the answer to a request whose view raised
        return {'exception': f'{type(exc).__name__}: {exc}'}
    body = _decoded_body(response.get('Content-Type', ''), response.content)
    return {'status': response.status_code, 'body': body}


def _get_archive(client: Client, url: str) -> dict[str, Any]:
    """Make a request answered with the name of an archive it wrote, and read the archive.

    The archive's name carries the time it was made, so the answer is its members instead.

    Parameters:
        client: The client.
        url: The request's path and query.

    Returns:
        The status and the archive's members (`_archive_members`), or the answer as
        `_get` gives it when it names no archive.
    """
    answer = _get(client, url)
    body = answer.get('body')
    if not isinstance(body, dict) or 'filename' not in body:
        return answer
    archive = Path(settings.TAR_FILE_PATH) / Path(body['filename']).name
    return {'status': answer['status'], 'body': _archive_members(archive)}


@contextlib.contextmanager
def _other_session() -> Iterator[BaseDatabaseWrapper]:
    """Open a second connection to the database, in a transaction until the context ends.

    Yields:
        The connection; its transaction is rolled back and the connection closed after.
    """
    holder = connections.create_connection(connection.alias)
    try:
        holder.set_autocommit(False)
        yield holder
    finally:
        holder.rollback()
        holder.close()


def _get_while_search_locked(client: Client, url: str) -> dict[str, Any]:
    """Make a request while another transaction holds its search's row, as a builder would.

    The request's search is registered without results, and a second connection locks its
    ``user_searches`` row; the request then waits for the lock as long as
    ``search_build_timeout`` lets it, and gives up.

    Parameters:
        client: The client.
        url: The request's path and query, whose search no earlier step made.

    Returns:
        The request's answer (`_get`).
    """
    selections, extras = url_to_search_params(RequestFactory().get(url).GET)
    assert selections is not None
    assert extras is not None
    search_id = set_user_search_number(selections, extras)
    with _other_session() as holder, holder.cursor() as cursor:
        cursor.execute('SELECT id FROM user_searches WHERE id = %s FOR UPDATE', [search_id])
        return _get(client, url)


def _get_while_table_locked(client: Client, url: str, table: str) -> dict[str, Any]:
    """Make a request while another session holds a lock that no read of a table can share.

    A statement reading the table waits for the lock until its time limit stops it, so the
    request takes the path of a statement that ran out of time.

    Parameters:
        client: The client.
        url: The request's path and query.
        table: The table to lock.

    Returns:
        The request's answer (`_get`).
    """
    with _other_session() as holder, holder.cursor() as cursor:
        cursor.execute(TABLE_LOCKS[holder.vendor].format(table=table))
        return _get(client, url)


def _get_without_version_table(client: Client, url: str) -> dict[str, Any]:
    """Make a request while the schema has no version table, and put the table back after.

    Parameters:
        client: The client.
        url: The request's path and query.

    Returns:
        The request's answer (`_get`).
    """
    with connection.cursor() as cursor:
        cursor.execute(f'ALTER TABLE {SCHEMA_VERSION_TABLE} RENAME TO {HIDDEN_VERSION_TABLE}')
    try:
        return _get(client, url)
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f'ALTER TABLE {HIDDEN_VERSION_TABLE} RENAME TO {SCHEMA_VERSION_TABLE}')


def _prune(options: dict[str, Any]) -> dict[str, Any]:
    """Run ``prune`` and return its report.

    Parameters:
        options: The command's options, by their names in ``call_command``.

    Returns:
        The report's lines, but for the one giving the table's size on disk.
    """
    output = io.StringIO()
    call_command('prune', stdout=output, **options)
    lines = output.getvalue().splitlines()
    return {'report': [line for line in lines if not line.startswith(PRUNE_SIZE_LINE_PREFIX)]}


def _count_rows() -> dict[str, Any]:
    """Return how many rows each of `COUNTED_TABLES` holds.

    Returns:
        Each table's row count, by its name.
    """
    counts = {}
    with connection.cursor() as cursor:
        for table in COUNTED_TABLES:
            cursor.execute(f'SELECT COUNT(*) FROM {table}')
            counts[table] = int(cursor.fetchone()[0])
    return {'rows': counts}


@contextlib.contextmanager
def _search_constants(values: dict[str, Any]) -> Iterator[None]:
    """Set constants of `opus_app.apps.search.views` for the length of the context.

    Parameters:
        values: Each constant's name and the value it takes.

    Yields:
        Nothing; each constant takes back its own value as the context ends.
    """
    with contextlib.ExitStack() as stack:
        for name, value in values.items():
            stack.enter_context(mock.patch.object(search_views, name, value))
        yield


def _make_step(step: dict[str, Any], clients: dict[str, Client]) -> dict[str, Any]:
    """Make one step and return its answer, without what the application logged.

    Parameters:
        step: The step (`import_tests.tools.web_requests.WebRequest.as_step`).
        clients: The clients so far, by name; a step naming a new one creates it.

    Returns:
        The answer.

    Raises:
        ValueError: If the step's action is not one of `ACTIONS`.
    """
    action = step['action']
    if action == 'prune':
        return _prune(step['options'])
    if action == 'count_rows':
        return _count_rows()
    if step['client'] not in clients:
        host = next(name for name in settings.ALLOWED_HOSTS if name != '*')
        clients[step['client']] = Client(HTTP_HOST=host)
    client = clients[step['client']]
    url = step['url']
    if action == 'get':
        return _get(client, url)
    if action == 'get_archive':
        return _get_archive(client, url)
    if action == 'get_while_search_locked':
        return _get_while_search_locked(client, url)
    if action == 'get_while_table_locked':
        return _get_while_table_locked(client, url, step['options']['table'])
    if action == 'get_without_version_table':
        return _get_without_version_table(client, url)
    raise ValueError(f'unknown action {action!r} in step {step["name"]!r}')


def serve(steps_file: str, answers_file: str) -> None:
    """Make every step a file lists, in order, and write each one's answer to another file.

    Parameters:
        steps_file: A JSON list of steps (`import_tests.tools.web_requests.WebRequest.as_step`).
        answers_file: Where the answers go: a JSON object holding, by each step's name, an
            object of its ``answer``, whose ``errors`` are the messages the application
            logged, and the ``statements`` it sent, each with its parameters, as text.
    """
    steps = json.loads(Path(steps_file).read_text(encoding='utf-8'))
    recorder = _ErrorRecorder()
    logging.getLogger().addHandler(recorder)
    clients: dict[str, Client] = {}
    results = {}
    for step in steps:
        statements = _StatementRecorder()
        recorder.messages = []
        with (
            connection.execute_wrapper(statements),
            override_settings(**step['settings']),
            _search_constants(step['constants']),
        ):
            answer = _make_step(step, clients)
        answer['errors'] = list(recorder.messages)
        results[step['name']] = {'answer': answer, 'statements': statements.statements}
    Path(answers_file).write_text(json.dumps(results, indent=1), encoding='utf-8')
