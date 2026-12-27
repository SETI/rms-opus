"""Tests for ``opus_manage runserver``, which serves static files marked to revalidate.

They need no database and start no server: the command's handler is built around a
stand-in for the application, and asked for files directly.
"""

from __future__ import annotations

from email.utils import formatdate
from typing import Any, cast

import pytest
from django.core.handlers.wsgi import WSGIHandler
from django.core.management import get_commands, load_command_class
from django.core.management.commands import runserver as django_runserver
from django.http import Http404, HttpResponse
from django.test import RequestFactory, override_settings

from opus_app.apps.tools.management.commands import runserver

#: A static file the application ships, and the path the development server serves it at.
_STATIC_PATH = '/static_media/js/widgets.js'


def _application(environ: Any, start_response: Any) -> HttpResponse:  # pragma: no cover
    """Stand in for the application, which no static request reaches."""
    del environ, start_response
    raise AssertionError('a static request reached the application')


def _handler() -> runserver.RevalidatingStaticFilesHandler:
    """Return the revalidating handler around the stand-in application."""
    return runserver.RevalidatingStaticFilesHandler(cast(WSGIHandler, _application))


@pytest.fixture
def application(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have runserver's handler wrap the stand-in rather than the application, which
    checks the schema as it loads."""
    monkeypatch.setattr(django_runserver, 'get_internal_wsgi_application', lambda: _application)


def test_runserver_is_the_tools_application_s() -> None:
    """Django finds the tools application's command first, not staticfiles'."""
    assert get_commands()['runserver'] == 'opus_app.apps.tools'
    command = load_command_class('opus_app.apps.tools', 'runserver')
    assert isinstance(command, runserver.Command)


def test_a_static_file_is_served_marked_to_revalidate() -> None:
    """The file comes whole, with Cache-Control: no-cache and its modification time."""
    response = _handler().get_response(RequestFactory().get(_STATIC_PATH))
    response.close()
    assert response.status_code == 200
    assert response['Cache-Control'] == 'no-cache'
    assert 'Last-Modified' in response


def test_an_unchanged_static_file_is_answered_not_modified() -> None:
    """A browser revalidating a copy as new as the file is told to keep it."""
    request = RequestFactory().get(_STATIC_PATH, HTTP_IF_MODIFIED_SINCE=formatdate(usegmt=True))
    response = _handler().get_response(request)
    response.close()
    assert response.status_code == 304
    assert response['Cache-Control'] == 'no-cache'


def test_a_missing_static_file_is_not_found() -> None:
    """A path no static file has raises Http404, which staticfiles' handler answers."""
    with pytest.raises(Http404):
        _handler().serve(RequestFactory().get('/static_media/js/no-such.js'))


@override_settings(DEBUG=True)
@pytest.mark.usefixtures('application')
def test_the_command_serves_static_files_with_the_revalidating_handler() -> None:
    """Where staticfiles would serve static files, the command serves them revalidating."""
    handler = runserver.Command().get_handler(use_static_handler=True, insecure_serving=False)
    assert isinstance(handler, runserver.RevalidatingStaticFilesHandler)
    assert handler.application is _application


@override_settings(DEBUG=True)
@pytest.mark.usefixtures('application')
def test_the_command_without_static_files_serves_none() -> None:
    """``--nostatic`` leaves the application unwrapped, as staticfiles' command does."""
    handler = runserver.Command().get_handler(use_static_handler=False, insecure_serving=False)
    assert handler is _application
