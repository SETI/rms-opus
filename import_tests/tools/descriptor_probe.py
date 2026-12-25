"""Resolve the import's bundle descriptors against a holdings tree, in a process of its own.

pdsfile keeps what it preloads, and whether it reads shelves alone, on its classes for the
life of the process, and offers no way to undo either. A test that needs the descriptors
resolved through pdsfile therefore starts a child process, has it run `preload` once, and
sends it each command line to `resolve`, so that the process running the other tests is
left as it was. Both functions are called in the child.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from opus_config import OPUS_CONFIG_ENV_VAR, load_config
from opus_import import cli, import_util
from opus_import.context import ImportContext

if TYPE_CHECKING:
    from collections.abc import Sequence


@dataclass(frozen=True)
class Resolved:
    """What one command line's bundle descriptors resolve to.

    Attributes:
        bundle_ids: The bundle ids `opus_import.import_util.yield_import_bundle_ids`
            yields, in order, or None when it exits the run.
        excluded: What `opus_import.import_util.excluded_bundle_ids` returns.
        logged: Every message logged while resolving, as its level and its text.
    """

    bundle_ids: tuple[str, ...] | None
    excluded: frozenset[str]
    logged: tuple[tuple[str, str], ...]

    def messages_at(self, level: str) -> list[str]:
        """Return the messages logged at one level, in order.

        Parameters:
            level: The level's name, such as ``fatal``.

        Returns:
            Their texts.
        """
        return [text for logged_level, text in self.logged if logged_level == level]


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


def resolve(bundles: Sequence[str], exclude: str | None) -> Resolved:
    """Resolve one command line's descriptors through the preloaded pdsfile.

    Parameters:
        bundles: The bundle arguments, each a comma-separated list of descriptors.
        exclude: The value of ``--exclude-bundles``, or None without the option.

    Returns:
        The bundle ids, the exclusions and the messages; a bad descriptor's message has no
        traceback in it.
    """
    args = cli._create_argument_parser().parse_args([])
    args.bundles = list(bundles)
    args.exclude_bundles = exclude
    args.log_suppress_traceback = True
    recorder = _Recorder()
    ctx = ImportContext(args=args, logger=recorder)
    excluded = frozenset(import_util.excluded_bundle_ids(ctx))
    bundle_ids: tuple[str, ...] | None
    try:
        bundle_ids = tuple(import_util.yield_import_bundle_ids(ctx))
    except SystemExit:
        bundle_ids = None
    return Resolved(bundle_ids, excluded, tuple(recorder.logged))
