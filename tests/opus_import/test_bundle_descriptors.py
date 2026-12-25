"""The bundle descriptors of the command line, resolved through pdsfile on the mini-holdings.

`opus_import.import_util.yield_import_bundle_ids` and
`opus_import.import_util.excluded_bundle_ids` are where every bundle name an operator
types enters the import. Every later comparison with the bundle registry and the
observation tables uses the names they return, and MySQL's ``ascii_general_ci`` matches
those columns without regard to case where PostgreSQL's ``"C"`` does not, so the names
have to come back spelled as the holdings spell them, whatever was typed.

pdsfile is preloaded once for the module from the checked-in mini-holdings fixture, as
`opus_import.cli` preloads it for a run.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from import_tests.tools import build_run
from opus_config import load_config
from opus_import import cli, import_util

from .conftest import RecordingLogger, default_arguments, make_context

if TYPE_CHECKING:
    from opus_import.context import ImportContext

#: The dummy configuration; the run reads no path from it, since both holdings are named.
_CI_CONFIG = Path(__file__).parents[1] / 'fixtures' / 'opus_ci.toml'


@pytest.fixture(scope='module', autouse=True)
def _mini_holdings(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Build the mini-holdings tree and preload pdsfile from it, shelves only."""
    paths = build_run.RunPaths.under(tmp_path_factory.mktemp('descriptor_holdings'))
    build_run.build_holdings_tree(paths)
    args = default_arguments()
    args.override_pds3_data_dir = str(paths.pds3_holdings)
    args.override_pds4_data_dir = str(paths.pds4_holdings)
    args.no_log_pdsfile = True
    cli._prepare_holdings(args, load_config(_CI_CONFIG), RecordingLogger())


def _context(*bundles: str, exclude: str | None = None) -> ImportContext:
    """Return a context whose command line names `bundles` and excludes `exclude`."""
    args = default_arguments()
    args.bundles = list(bundles)
    args.exclude_bundles = exclude
    return make_context(args=args)


def _named(*bundles: str, exclude: str | None = None) -> list[str]:
    """Return the bundle ids a command line naming `bundles` yields."""
    return list(import_util.yield_import_bundle_ids(_context(*bundles, exclude=exclude)))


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
def test_a_bundle_id_in_any_case_yields_the_holdings_spelling(typed: str, stored: str) -> None:
    """A PDS3 bundle is spelled in upper case and a PDS4 one in lower, however typed."""
    assert _named(typed) == [stored]


@pytest.mark.parametrize(
    'typed',
    [
        'volumes/GO_0xxx/GO_0011',
        'volumes/go_0xxx/go_0011',
        'GO_0xxx/GO_0011',
        'previews/GO_0xxx/GO_0011',
    ],
)
def test_a_holdings_path_of_a_bundle_yields_its_bundle_id(typed: str) -> None:
    """The id, not the path, is what the registry and the observation tables hold."""
    assert _named(typed) == ['GO_0011']


def test_a_pds4_holdings_path_of_a_bundle_yields_its_bundle_id() -> None:
    """The bundle of a PDS4 path, in upper case, is its lower-case id."""
    typed = 'bundles/URANUS_OCCS_EARTHBASED/URANUS_OCC_U14_OPMT_106CM'
    assert _named(typed) == ['uranus_occ_u14_opmt_106cm']


def test_a_bundleset_in_any_case_yields_its_bundles_new_horizons_reversed() -> None:
    """A bundleset's children are pdsfile's names, the raw New Horizons bundle last.

    pdsfile hands out one cached list of a bundleset's children, so the second time the
    bundleset is named shows that reversing the order does not reverse that list too.
    """
    assert _named('vg_28XX') == ['VG_2801', 'VG_2802', 'VG_2803', 'VG_2810']
    assert _named('volumes/vg_28xx') == ['VG_2801', 'VG_2802', 'VG_2803', 'VG_2810']
    assert _named('bundles/URANUS_OCCS_EARTHBASED') == ['uranus_occ_u14_opmt_106cm']
    assert _named('nhxxlo_xxxx') == ['NHKELO_2001', 'NHKELO_1001']
    assert _named('NHxxLO_xxxx') == ['NHKELO_2001', 'NHKELO_1001']


def test_a_shorthand_in_any_case_yields_its_bundles() -> None:
    """``gossi`` is ``GOSSI``, and ``vgpps`` is ``VGPPS``."""
    assert _named('gossi,vgpps') == ['GO_0011', 'VG_2801']


def test_descriptors_are_split_on_commas_and_arguments_in_order() -> None:
    """Every argument's comma-separated descriptors, in the order given."""
    assert _named('vg_2803,GO_0011', 'coiss_2055') == ['VG_2803', 'GO_0011', 'COISS_2055']


def test_an_exclusion_in_another_case_drops_the_bundle() -> None:
    """``--exclude-bundles vg_2802`` drops ``VG_2802`` from its bundleset, and says so."""
    ctx = _context('VG_28xx', exclude='vg_2802')
    assert list(import_util.yield_import_bundle_ids(ctx)) == ['VG_2801', 'VG_2803', 'VG_2810']
    assert 'Excluding bundle: VG_2802' in ctx.logger.messages_at('info')


def test_an_exclusion_names_each_bundle_as_the_holdings_spell_it() -> None:
    """A name pdsfile resolves to a bundle is its bundle id; any other name is kept as typed."""
    ctx = _context(
        exclude='go_0011,volumes/VG_28xx/vg_2801,uranus_occ_u14_opmt_106CM,VG_28xx,NO_SUCH'
    )
    assert import_util.excluded_bundle_ids(ctx) == {
        'GO_0011',
        'VG_2801',
        'uranus_occ_u14_opmt_106cm',
        'VG_28xx',
        'NO_SUCH',
    }


def test_no_exclusion_excludes_nothing() -> None:
    """Without ``--exclude-bundles`` the set is empty."""
    assert import_util.excluded_bundle_ids(_context()) == set()


def test_no_descriptor_yields_nothing() -> None:
    """A command line naming no bundle names none."""
    assert _named() == []


def test_a_path_inside_a_bundle_is_refused() -> None:
    """A directory below a bundle is neither a bundle nor a bundleset."""
    ctx = _context('volumes/COISS_2xxx/coiss_2055/data')
    with pytest.raises(SystemExit):
        list(import_util.yield_import_bundle_ids(ctx))
    assert ctx.logger.messages_at('fatal') == [
        'Bundle descriptor not a bundle or bundleset: volumes/COISS_2xxx/coiss_2055/data'
    ]


def test_every_bad_descriptor_is_reported_before_the_run_exits() -> None:
    """Two descriptors pdsfile cannot resolve are both logged."""
    ctx = _context('NO_SUCH,ALSO_MISSING')
    ctx.args.log_suppress_traceback = True
    with pytest.raises(SystemExit):
        list(import_util.yield_import_bundle_ids(ctx))
    assert ctx.logger.messages_at('fatal') == [
        'Bad bundle descriptor NO_SUCH',
        'Bad bundle descriptor ALSO_MISSING',
    ]
