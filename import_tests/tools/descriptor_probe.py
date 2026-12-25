"""Resolve the import's bundle descriptors against a holdings tree, in a process of its own.

pdsfile keeps what it preloads, and whether it reads shelves alone, on its classes for the
life of the process, and offers no way to undo either. A test that needs the descriptors
resolved through pdsfile therefore starts a child process running `serve`, which runs
`preload` once and then `resolve` for each command line the test sends it, so that the
process running the other tests is left as it was. All three functions are called in the
child.
"""

from __future__ import annotations

import os
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from opus_config import OPUS_CONFIG_ENV_VAR, load_config
from opus_import import bundle_descriptors, cli
from opus_import.context import ImportContext

if TYPE_CHECKING:
    from collections.abc import Sequence
    from multiprocessing.connection import Connection


@dataclass(frozen=True)
class Resolved:
    """What one command line's bundle descriptors resolve to.

    Attributes:
        bundle_ids: The bundle ids `opus_import.bundle_descriptors.yield_import_bundle_ids`
            yields, in order, or None when it exits the run.
        excluded: What `opus_import.bundle_descriptors.excluded_bundle_ids` returns, or
            None when it exits the run.
        logged: Every message logged while yielding the bundle ids, as its level and its
            text.
        excluded_logged: Every message logged while resolving the exclusions alone.
    """

    bundle_ids: tuple[str, ...] | None
    excluded: frozenset[str] | None
    logged: tuple[tuple[str, str], ...]
    excluded_logged: tuple[tuple[str, str], ...]

    def messages_at(self, level: str, *, of_exclusions: bool = False) -> list[str]:
        """Return the messages logged at one level, in order.

        Parameters:
            level: The level's name, such as ``fatal``.
            of_exclusions: Read the messages of resolving the exclusions alone rather
                than those of yielding the bundle ids.

        Returns:
            Their texts.
        """
        logged = self.excluded_logged if of_exclusions else self.logged
        return [text for logged_level, text in logged if logged_level == level]


class _Recorder:
    """The logger a resolution writes to, which keeps each message."""

    def __init__(self) -> None:
        self.logged: list[tuple[str, str]] = []

    def log(self, level: str, msg: str, *_args: Any, **_kwargs: Any) -> None:
        """Keep one message.

        Parameters:
            level: The level's name.
            msg: The text.
        """
        self.logged.append((level, msg))


def preload(pds3_holdings: str, pds4_holdings: str, config_path: str) -> None:
    """Preload pdsfile from two holdings trees, shelves only, as a run of the import does.

    Parameters:
        pds3_holdings: The PDS3 holdings directory.
        pds4_holdings: The PDS4 holdings directory.
        config_path: The configuration file; no path is read from it, since both holdings
            are named.
    """
    os.environ[OPUS_CONFIG_ENV_VAR] = config_path
    args = cli._create_argument_parser().parse_args([])
    args.override_pds3_data_dir = pds3_holdings
    args.override_pds4_data_dir = pds4_holdings
    args.no_log_pdsfile = True
    # The logger is unused: with no_log_pdsfile, pdsfile is not given it.
    cli._prepare_holdings(args, load_config(Path(config_path)), _Recorder())


def resolve(bundles: Sequence[str], exclude: str | None, *, join: bool = False) -> Resolved:
    """Resolve one command line's descriptors through the preloaded pdsfile.

    Parameters:
        bundles: The bundle arguments, each a comma-separated list of descriptors.
        exclude: The value of ``--exclude-bundles``, or None without the option.
        join: Whether the command line has ``--join``, which acts on bundles though it
            names none.

    Returns:
        The bundle ids, the exclusions and the messages of each; a bad descriptor's
        message has no traceback in it.
    """
    args = cli._create_argument_parser().parse_args([])
    args.bundles = list(bundles)
    args.exclude_bundles = exclude
    args.join = join
    args.log_suppress_traceback = True
    excluded_recorder = _Recorder()
    excluded: frozenset[str] | None
    try:
        excluded = frozenset(
            bundle_descriptors.excluded_bundle_ids(
                ImportContext(args=args, logger=excluded_recorder)
            )
        )
    except SystemExit:
        excluded = None
    recorder = _Recorder()
    bundle_ids: tuple[str, ...] | None
    try:
        bundle_ids = tuple(
            bundle_descriptors.yield_import_bundle_ids(ImportContext(args=args, logger=recorder))
        )
    except SystemExit:
        bundle_ids = None
    return Resolved(bundle_ids, excluded, tuple(recorder.logged), tuple(excluded_recorder.logged))


def serve(connection: Connection, pds3_holdings: str, pds4_holdings: str, config_path: str) -> None:
    """Preload pdsfile, then answer each command line sent on a connection until it closes.

    Each request is the bundle arguments, the value of ``--exclude-bundles`` and whether
    the command line joins the queue, as `resolve` takes them. Each answer is the `Resolved`, or, when resolving raised, the
    traceback's text.

    Parameters:
        connection: The child's end of a pipe to the test.
        pds3_holdings: The PDS3 holdings directory.
        pds4_holdings: The PDS4 holdings directory.
        config_path: The configuration file, as `preload` takes it.
    """
    preload(pds3_holdings, pds4_holdings, config_path)
    while True:
        try:
            bundles, exclude, join = connection.recv()
        except EOFError:
            return
        try:
            answer: Resolved | str = resolve(bundles, exclude, join=join)
        except Exception:
            answer = traceback.format_exc()
        connection.send(answer)
