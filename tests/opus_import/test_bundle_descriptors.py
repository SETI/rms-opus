"""The bundle descriptors of the command line, resolved through pdsfile on the mini-holdings.

`opus_import.import_util.yield_import_bundle_ids` and
`opus_import.import_util.excluded_bundle_ids` are where every bundle name an operator
types enters the import. Every later comparison with the bundle registry and the
observation tables uses the names they return, and MySQL's ``ascii_general_ci`` matches
those columns without regard to case where PostgreSQL's ``"C"`` does not, so the names
have to come back spelled as the holdings spell them, whatever was typed.

pdsfile is preloaded from the checked-in mini-holdings fixture in a child process
(`import_tests.tools.descriptor_probe`), once for the module, because a preload stays on
pdsfile's classes for the life of its process.
"""

from __future__ import annotations

import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import pytest

from import_tests.tools import build_run, descriptor_probe
from opus_import import import_all, import_util

if TYPE_CHECKING:
    from collections.abc import Iterator

    from import_tests.tools.descriptor_probe import Resolved

#: The dummy configuration; the run reads no path from it, since both holdings are named.
_CI_CONFIG = Path(__file__).parents[1] / 'fixtures' / 'opus_ci.toml'

#: How long one resolution may take, in seconds; the first one includes the preload.
_RESOLVE_TIMEOUT = 120


class _Resolve(Protocol):
    """Resolve the descriptors of one command line."""

    def __call__(self, *bundles: str, exclude: str | None = None) -> Resolved: ...


@pytest.fixture(scope='module')
def resolve(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Resolve]:
    """Build the mini-holdings tree and resolve descriptors in a child preloaded from it.

    Yields:
        A function taking the bundle arguments, and ``exclude`` for ``--exclude-bundles``.
    """
    paths = build_run.RunPaths.under(tmp_path_factory.mktemp('descriptor_holdings'))
    build_run.build_holdings_tree(paths)
    with ProcessPoolExecutor(
        max_workers=1,
        mp_context=multiprocessing.get_context('spawn'),
        initializer=descriptor_probe.preload,
        initargs=(str(paths.pds3_holdings), str(paths.pds4_holdings), str(_CI_CONFIG)),
    ) as child:

        def resolved(*bundles: str, exclude: str | None = None) -> Resolved:
            future = child.submit(descriptor_probe.resolve, list(bundles), exclude)
            return future.result(timeout=_RESOLVE_TIMEOUT)

        yield resolved


def _ids(resolved: Resolved) -> list[str]:
    """Return the bundle ids of a resolution that did not exit."""
    assert resolved.bundle_ids is not None, resolved.logged
    return list(resolved.bundle_ids)


@pytest.mark.parametrize(
    ('typed', 'stored'),
    [
        ('GO_0011', 'GO_0011'),
        ('go_0011', 'GO_0011'),
        ('Coiss_2055', 'COISS_2055'),
        ('uranus_occ_u14_opmt_106cm', 'uranus_occ_u14_opmt_106cm'),
        ('URANUS_OCC_U14_OPMT_106CM', 'uranus_occ_u14_opmt_106cm'),
    ],
)
def test_a_bundle_id_in_any_case_yields_the_holdings_spelling(
    resolve: _Resolve, typed: str, stored: str
) -> None:
    """A PDS3 bundle is spelled in upper case and a PDS4 one in lower, however typed."""
    assert _ids(resolve(typed)) == [stored]


@pytest.mark.parametrize(
    'typed',
    [
        'volumes/GO_0xxx/GO_0011',
        'volumes/go_0xxx/go_0011',
        'GO_0xxx/GO_0011',
        'previews/GO_0xxx/GO_0011',
    ],
)
def test_a_holdings_path_of_a_bundle_yields_its_bundle_id(resolve: _Resolve, typed: str) -> None:
    """The id, not the path, is what the registry and the observation tables hold."""
    assert _ids(resolve(typed)) == ['GO_0011']


def test_a_pds4_holdings_path_of_a_bundle_yields_its_bundle_id(resolve: _Resolve) -> None:
    """The bundle of a PDS4 path, in upper case, is its lower-case id."""
    typed = 'bundles/URANUS_OCCS_EARTHBASED/URANUS_OCC_U14_OPMT_106CM'
    assert _ids(resolve(typed)) == ['uranus_occ_u14_opmt_106cm']


def test_a_bundleset_in_any_case_yields_its_bundles_new_horizons_reversed(
    resolve: _Resolve,
) -> None:
    """A bundleset's children are pdsfile's names, the raw New Horizons bundle last.

    pdsfile hands out one cached list of a bundleset's children, so the second time the
    bundleset is named shows that reversing the order does not reverse that list too.
    """
    assert _ids(resolve('vg_28XX')) == ['VG_2801', 'VG_2802', 'VG_2803', 'VG_2810']
    assert _ids(resolve('volumes/vg_28xx')) == ['VG_2801', 'VG_2802', 'VG_2803', 'VG_2810']
    assert _ids(resolve('bundles/URANUS_OCCS_EARTHBASED')) == ['uranus_occ_u14_opmt_106cm']
    assert _ids(resolve('nhxxlo_xxxx')) == ['NHKELO_2001', 'NHKELO_1001']
    assert _ids(resolve('NHxxLO_xxxx')) == ['NHKELO_2001', 'NHKELO_1001']


def test_a_shorthand_in_any_case_yields_its_bundles(resolve: _Resolve) -> None:
    """``gossi`` is ``GOSSI``, and ``vgpps`` is ``VGPPS``."""
    assert _ids(resolve('gossi,vgpps')) == ['GO_0011', 'VG_2801']


def test_the_all_shorthand_names_what_the_full_import_names() -> None:
    """``ALL`` and `opus_import.import_all.BUNDLE_SETS` stand for the same bundlesets."""
    full = [
        descriptor
        for name in import_all.BUNDLE_SETS
        for descriptor in import_util._SHORTHANDS.get(name.upper(), [name])
    ]
    assert sorted(import_util._SHORTHANDS['ALL']) == sorted(full)


def test_descriptors_are_split_on_commas_and_arguments_in_order(resolve: _Resolve) -> None:
    """Every argument's comma-separated descriptors, in the order given."""
    resolved = resolve('vg_2803,GO_0011', 'coiss_2055')
    assert _ids(resolved) == ['VG_2803', 'GO_0011', 'COISS_2055']


def test_an_exclusion_in_another_case_drops_the_bundle(resolve: _Resolve) -> None:
    """``--exclude-bundles vg_2802`` drops ``VG_2802`` from its bundleset, and says so."""
    resolved = resolve('VG_28xx', exclude='vg_2802')
    assert _ids(resolved) == ['VG_2801', 'VG_2803', 'VG_2810']
    assert 'Excluding bundle: VG_2802' in resolved.messages_at('info')


def test_an_exclusion_names_each_bundle_as_the_holdings_spell_it(resolve: _Resolve) -> None:
    """A name pdsfile resolves to a bundle is its bundle id; any other name is kept as typed."""
    resolved = resolve(
        exclude='go_0011,volumes/VG_28xx/vg_2801,uranus_occ_u14_opmt_106CM,VG_28xx,NO_SUCH'
    )
    assert resolved.excluded == {
        'GO_0011',
        'VG_2801',
        'uranus_occ_u14_opmt_106cm',
        'VG_28xx',
        'NO_SUCH',
    }


def test_an_exclusion_reaches_a_bundle_with_its_bundlesets_name(
    resolve: _Resolve,
) -> None:
    """The name alone resolves to the bundleset, so its bundle of that name is excluded too."""
    name = 'cassini_uvis_solarocc_beckerjarmak2023'
    assert _ids(resolve(name)) == [name]
    resolved = resolve(name, exclude=name.upper())
    assert resolved.excluded == {name.upper(), name}
    assert _ids(resolved) == []


@pytest.mark.parametrize(
    'descriptor', ['COISS_2055', 'COISS_2055/data', 'VG_28xx', 'NO_SUCH'], ids=str
)
def test_a_descriptor_that_is_itself_excluded_names_no_bundle(
    resolve: _Resolve, descriptor: str
) -> None:
    """Whatever it resolves to (a bundle, a path inside one, a bundleset, nothing) or not."""
    resolved = resolve(descriptor, exclude=descriptor)
    assert _ids(resolved) == []
    assert resolved.messages_at('info') == [f'Excluding bundle: {descriptor}']
    assert resolved.messages_at('fatal') == []


def test_no_exclusion_excludes_nothing(resolve: _Resolve) -> None:
    """Without ``--exclude-bundles`` the set is empty."""
    assert resolve().excluded == set()


def test_no_descriptor_yields_nothing(resolve: _Resolve) -> None:
    """A command line naming no bundle names none."""
    assert _ids(resolve()) == []


def test_a_path_inside_a_bundle_is_refused(resolve: _Resolve) -> None:
    """A directory below a bundle is neither a bundle nor a bundleset."""
    resolved = resolve('volumes/COISS_2xxx/coiss_2055/data')
    assert resolved.bundle_ids is None
    assert resolved.messages_at('fatal') == [
        'Bundle descriptor not a bundle or bundleset: volumes/COISS_2xxx/coiss_2055/data'
    ]


def test_every_bad_descriptor_is_reported_before_the_run_exits(resolve: _Resolve) -> None:
    """Two descriptors pdsfile cannot resolve are both logged."""
    resolved = resolve('NO_SUCH,ALSO_MISSING')
    assert resolved.bundle_ids is None
    assert resolved.messages_at('fatal') == [
        'Bad bundle descriptor NO_SUCH',
        'Bad bundle descriptor ALSO_MISSING',
    ]
