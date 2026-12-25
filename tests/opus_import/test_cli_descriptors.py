"""Tests for where `opus_import.cli` resolves the bundle descriptors of the command line.

Every invocation that prepares the holdings validates the descriptors it is given,
``--exclude-bundles`` included, once they are prepared and before it opens the database,
whether or not it acts on bundles; one that reads no holdings refuses the option.
"""

from __future__ import annotations

import pytest

from opus_import import bundle_descriptors, cli
from opus_import.context import ImportContext

from .conftest import RecordingLogger, main_until_refused


@pytest.mark.parametrize(
    ('arguments', 'refusal'),
    [
        (
            ['--carry-over-sessions-from', 'opus_old'],
            '--carry-over-sessions-from runs alone; it is refused with --exclude-bundles',
        ),
        (['--check', 'serve'], '--check runs alone; it is refused with --exclude-bundles'),
        (
            ['--begin-generation'],
            '--begin-generation runs alone; it is refused with --exclude-bundles',
        ),
    ],
    ids=['carry-over', 'check', 'generation command'],
)
def test_an_invocation_that_reads_no_holdings_refuses_an_exclusion(
    arguments: list[str], refusal: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It could not resolve the descriptors, so it refuses them before anything opens,
    as it refuses the bundles they would leave out."""
    logger, opened = main_until_refused([*arguments, '--exclude-bundles', 'VG_28xx'], monkeypatch)
    assert opened == []
    assert logger.messages_at('fatal') == [refusal]


def _main_resolving(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch
) -> tuple[RecordingLogger, list[object], list[object]]:
    """Run `cli.main` until it exits, recording the holdings preparation and every
    resolution of descriptors; an exclusion of ``BAD`` is refused.

    Returns:
        The logger, the connections it would have opened, and the events in order.
    """
    events: list[object] = []
    monkeypatch.setattr(cli, '_prepare_holdings', lambda *args: events.append('prepare'))

    def resolve_all(ctx: ImportContext, values: list[str]) -> list[str] | None:
        events.append(list(values))
        return None if values == ['BAD'] else []

    monkeypatch.setattr(bundle_descriptors, '_resolve_all', resolve_all)
    logger, opened = main_until_refused(arguments, monkeypatch)
    return logger, opened, events


@pytest.mark.parametrize(
    'arguments',
    [['--import'], ['--join'], ['--register-bundles', 'COISS_2055'], ['--requeue', 'COISS_2055']],
    ids=str,
)
def test_a_bad_exclusion_ends_the_run_after_the_preload_and_before_the_database_opens(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An invocation acting on bundles resolves its exclusion with the holdings prepared,
    and a bad one has it change nothing, since it has not opened the database."""
    _logger, opened, events = _main_resolving([*arguments, '--exclude-bundles', 'BAD'], monkeypatch)
    assert events == ['prepare', arguments[1:], ['BAD']]
    assert opened == []


@pytest.mark.parametrize(
    'arguments',
    [['--finalize'], ['--scorched-earth', '--yes'], ['--validate'], ['--import-dictionary']],
    ids=str,
)
def test_a_bad_exclusion_ends_an_invocation_acting_on_no_bundle_before_the_database_opens(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``opus_import_all`` hands its erase the options it hands its importers, so a
    mistyped exclusion ends the run before anything is erased."""
    _logger, opened, events = _main_resolving([*arguments, '--exclude-bundles', 'BAD'], monkeypatch)
    assert events == ['prepare', [], ['BAD']]
    assert opened == []


@pytest.mark.parametrize(
    'arguments',
    [['--finalize'], ['--scorched-earth', '--yes'], ['--validate'], ['--import-dictionary']],
    ids=str,
)
def test_a_good_exclusion_lets_an_invocation_acting_on_no_bundle_go_on(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validated, it goes on to the database, where this run ends at the stand-in; what
    the step does is not changed by it, since only an invocation acting on bundles
    applies the exclusion (`bundle_descriptors.uses_bundles`)."""
    _logger, opened, events = _main_resolving(
        [*arguments, '--exclude-bundles', 'GOOD'], monkeypatch
    )
    assert events == ['prepare', [], ['GOOD']]
    assert len(opened) == 1
