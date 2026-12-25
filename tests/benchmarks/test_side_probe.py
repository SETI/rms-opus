"""Tests for the questions `benchmarks.side_probe` asks a side's own code."""

import sys

import pytest

from benchmarks import side_probe
from opus_import import bundle_descriptors, import_util


def test_a_side_with_the_descriptor_module_resolves_through_it() -> None:
    """This checkout's resolver is its own module."""
    assert side_probe._descriptor_resolver() is bundle_descriptors


def test_a_side_from_before_the_descriptor_module_resolves_through_import_util(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A before side of an A/B can predate the module, and its resolver is in import_util.

    None in ``sys.modules`` makes the import fail as it does where the file is missing.
    """
    monkeypatch.setitem(sys.modules, 'opus_import.bundle_descriptors', None)
    assert side_probe._descriptor_resolver() is import_util


@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('bundles', ['VG_28xx,GO_0011']),
        ('exclude_bundles', None),
        ('do_import', True),
        ('join', False),
    ],
)
def test_the_probe_expands_a_group_as_an_import_naming_it(field: str, value: object) -> None:
    """The arguments are an ``--import`` of the group with nothing excluded."""
    assert getattr(side_probe._import_arguments('VG_28xx,GO_0011'), field) == value


def test_the_probe_s_arguments_act_on_bundles() -> None:
    """This checkout's resolver reads whether the invocation acts on bundles from them."""
    assert bundle_descriptors.uses_bundles(side_probe._import_arguments('GO_0011'))
