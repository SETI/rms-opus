"""``opus_manage runserver``: Django's development server, with static files revalidated.

Django's development server sends a static file with ``Last-Modified`` and no
``Cache-Control``, so a browser may reuse its copy without asking, and the version suffix
on OPUS's script and stylesheet URLs changes only when the distribution is reinstalled,
not when the checkout changes branch. This command is ``django.contrib.staticfiles``'s
``runserver`` with each static file it serves marked ``Cache-Control: no-cache``: the
browser asks again every time, and the server answers an unchanged file with 304 Not
Modified, so a file changed on disk is fetched on the next load. Only the development
server serves static files this way; a deployed site's web server serves them itself.

The command takes ``runserver``'s name from ``django.contrib.staticfiles`` because Django
gives a command name to the application listed first in ``INSTALLED_APPS``, and the tools
application is listed before it.
"""

from __future__ import annotations

from typing import Any

from django.contrib.staticfiles.handlers import StaticFilesHandler
from django.contrib.staticfiles.management.commands.runserver import (
    Command as StaticFilesRunserverCommand,
)
from django.http import FileResponse, HttpRequest, HttpResponse

#: The header that makes a browser revalidate a static file each time it uses it.
REVALIDATE = 'no-cache'


class RevalidatingStaticFilesHandler(StaticFilesHandler):
    """Serve static files as ``django.contrib.staticfiles`` does, marked to revalidate."""

    def serve(self, request: HttpRequest) -> HttpResponse | FileResponse:
        """Serve the request's static file with ``Cache-Control: no-cache``.

        Parameters:
            request: A request for a path under ``STATIC_URL``.

        Returns:
            The file, or 304 Not Modified when the request's ``If-Modified-Since`` is
            not older than the file.

        Raises:
            django.http.Http404: If no static file has the path.
        """
        response = super().serve(request)
        response['Cache-Control'] = REVALIDATE
        return response


class Command(StaticFilesRunserverCommand):
    """``runserver``, serving static files with `RevalidatingStaticFilesHandler`."""

    def get_handler(self, *args: Any, **options: Any) -> Any:
        """Return the handler ``django.contrib.staticfiles`` would, revalidating its files.

        Parameters:
            args: The positional arguments of ``runserver``'s ``get_handler``.
            options: The command's options.

        Returns:
            A `RevalidatingStaticFilesHandler` around the application where
            ``django.contrib.staticfiles`` would wrap it in its own handler, and the
            handler it returns otherwise.
        """
        handler = super().get_handler(*args, **options)
        if isinstance(handler, StaticFilesHandler):
            return RevalidatingStaticFilesHandler(handler.application)
        return handler
