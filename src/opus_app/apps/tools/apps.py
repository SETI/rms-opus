"""The configuration of the `tools` app, which prepares each database connection."""

from typing import Any

from django.apps import AppConfig
from django.db.backends.signals import connection_created

from opus_app.apps.tools import sql_dialect


def prepare_connection(*, connection: Any, **kwargs: Any) -> None:
    """Have the brand's dialect prepare a connection Django has just opened.

    Parameters:
        connection: The connection, Django's wrapper of it.
        **kwargs: The signal's other arguments: the signal, and its sender, the backend's
            connection wrapper class.
    """
    sql_dialect.for_vendor(connection.vendor).prepare_connection(connection)


class ToolsConfig(AppConfig):
    """The `tools` app, which reads no table of its own."""

    name = 'opus_app.apps.tools'

    def ready(self) -> None:
        """Prepare every connection Django opens (`prepare_connection`)."""
        connection_created.connect(prepare_connection)
