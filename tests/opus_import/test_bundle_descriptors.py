"""The bundle descriptors of the command line, resolved through pdsfile on the mini-holdings.

`opus_import.bundle_descriptors.yield_import_bundle_ids` and
`opus_import.bundle_descriptors.excluded_bundle_ids` are where every bundle name an
operator types enters the import. Every later comparison with the bundle registry and the
observation tables uses the names they return, and MySQL's ``ascii_general_ci`` matches
those columns without regard to case where PostgreSQL's ``"C"`` does not, so the names
have to come back spelled as the holdings spell them, whatever was typed. A selection and
an exclusion are resolved alike, so the same text names the same bundles on either side.

pdsfile is preloaded from the checked-in mini-holdings fixture in a child process
(`import_tests.tools.descriptor_probe`), once for the module, because a preload stays on
pdsfile's classes for the life of its process.
"""

from __future__ import annotations

import multiprocessing
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

import pytest

from import_tests.tools import build_run, descriptor_probe, fixture_layout
from opus_import import bundle_descriptors, cli, import_all

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import pdsfile

    from import_tests.tools.descriptor_probe import Resolved

#: The dummy configuration; the run reads no path from it, since both holdings are named.
_CI_CONFIG = Path(__file__).parents[1] / 'fixtures' / 'opus_ci.toml'

#: How long one resolution may take, in seconds; the first one includes the preload.
_RESOLVE_TIMEOUT = 120

#: How long a child that is told to stop is given before it is killed, in seconds.
_STOP_TIMEOUT = 10


class _Resolve(Protocol):
    """Resolve the descriptors of one command line."""

    def __call__(
        self, *bundles: str, exclude: str | None = None, join: bool = False
    ) -> Resolved: ...


class _Child:
    """A child process that answers resolutions over a pipe, stopped when one hangs.

    Parameters:
        target: What the child runs, given its end of the pipe and then `args`.
        args: The target's further arguments.
        timeout: How long an answer may take, in seconds.
    """

    def __init__(self, target: Callable[..., None], args: tuple[Any, ...], timeout: float) -> None:
        context = multiprocessing.get_context('spawn')
        self._connection, child_end = context.Pipe()
        self._process = context.Process(target=target, args=(child_end, *args), daemon=True)
        self._process.start()
        child_end.close()
        self._timeout = timeout

    def ask(self, request: Any) -> Any:
        """Send a request and return the child's answer.

        Parameters:
            request: What to send.

        Returns:
            The answer.

        Raises:
            RuntimeError: If the child answered with a traceback's text.
            pytest.fail.Exception: If no answer came within the timeout; the child is
                stopped first.
        """
        self._connection.send(request)
        if not self._connection.poll(self._timeout):
            self.stop()
            pytest.fail(f'The descriptor child gave no answer in {self._timeout} s')
        answer = self._connection.recv()
        if isinstance(answer, str):
            raise RuntimeError(answer)
        return answer

    def stop(self) -> None:
        """Close the pipe, which ends the child's loop, and kill it if it does not end."""
        self._connection.close()
        self._process.join(_STOP_TIMEOUT)
        if self._process.is_alive():
            self._process.kill()
            self._process.join()


def _archive_and_checksum_overlay(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return an overlay giving ``VG_28xx`` an archive and a checksum directory.

    As in the holdings, each holds one file per bundle, named with a dot.
    """
    overlay = tmp_path_factory.mktemp('descriptor_overlay')
    pds3 = overlay / fixture_layout.PDS3_ROOT_NAME
    for directory, name in (
        ('archives-volumes', 'VG_2801.tar.gz'),
        ('checksums-volumes', 'VG_2801_md5.txt'),
    ):
        (pds3 / directory / 'VG_28xx').mkdir(parents=True)
        (pds3 / directory / 'VG_28xx' / name).touch()
    (overlay / fixture_layout.PDS4_ROOT_NAME).mkdir()
    return overlay


@pytest.fixture(scope='module')
def resolve(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Resolve]:
    """Build the mini-holdings tree and resolve descriptors in a child preloaded from it.

    Yields:
        A function taking the bundle arguments, ``exclude`` for ``--exclude-bundles`` and
        ``join`` for ``--join``.
    """
    paths = build_run.RunPaths.under(tmp_path_factory.mktemp('descriptor_holdings'))
    build_run.build_holdings_tree(paths, overlay=_archive_and_checksum_overlay(tmp_path_factory))
    child = _Child(
        descriptor_probe.serve,
        (str(paths.pds3_holdings), str(paths.pds4_holdings), str(_CI_CONFIG)),
        _RESOLVE_TIMEOUT,
    )

    def resolved(*bundles: str, exclude: str | None = None, join: bool = False) -> Resolved:
        answer: Resolved = child.ask((list(bundles), exclude, join))
        return answer

    try:
        yield resolved
    finally:
        child.stop()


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
        for descriptor in bundle_descriptors._SHORTHANDS.get(name.upper(), [name])
    ]
    assert sorted(bundle_descriptors._SHORTHANDS['ALL']) == sorted(full)


def test_descriptors_are_split_on_commas_and_arguments_in_order(resolve: _Resolve) -> None:
    """Every argument's comma-separated descriptors, in the order given."""
    resolved = resolve('vg_2803,GO_0011', 'coiss_2055')
    assert _ids(resolved) == ['VG_2803', 'GO_0011', 'COISS_2055']


@pytest.mark.parametrize(
    ('bundles', 'expected'),
    [
        (('VG_2801,vg_2801',), ['VG_2801']),
        (('VG_28xx,VG_2801',), ['VG_2801', 'VG_2802', 'VG_2803', 'VG_2810']),
        (('VG_2803,VG_28xx',), ['VG_2803', 'VG_2801', 'VG_2802', 'VG_2810']),
        (('GO_0011', 'vgpps,go_0011'), ['GO_0011', 'VG_2801']),
    ],
    ids=['same bundle', 'bundleset first', 'bundle first', 'across arguments'],
)
def test_a_bundle_named_twice_is_yielded_once_where_first_named(
    resolve: _Resolve, bundles: tuple[str, ...], expected: list[str]
) -> None:
    """A bundle reached by two descriptors is imported once, in its first place."""
    assert _ids(resolve(*bundles)) == expected


#: The bundles the exclusion tests select, in the order they are yielded.
_SELECTED = ('COISS_2xxx', 'VG_28xx', 'uranus_occs_earthbased', 'NHxxLO_xxxx', 'GO_0011')
_SELECTED_IDS = [
    'COISS_2055',
    'VG_2801',
    'VG_2802',
    'VG_2803',
    'VG_2810',
    'uranus_occ_u14_opmt_106cm',
    'NHKELO_2001',
    'NHKELO_1001',
    'GO_0011',
]


@pytest.mark.parametrize(
    ('exclude', 'expected'),
    [
        ('vg_2802', {'VG_2802'}),
        ('coiss_2xxx', {'COISS_2055'}),
        ('volumes/COISS_2xxx', {'COISS_2055'}),
        ('VG_28xx', {'VG_2801', 'VG_2802', 'VG_2803', 'VG_2810'}),
        ('VG_28xx/', {'VG_2801', 'VG_2802', 'VG_2803', 'VG_2810'}),
        ('URANUS_OCCS_EARTHBASED', {'uranus_occ_u14_opmt_106cm'}),
        ('nhxxlo_xxxx', {'NHKELO_2001', 'NHKELO_1001'}),
        ('vgPPs,GoSsI', {'VG_2801', 'GO_0011'}),
    ],
    ids=[
        'bundle in another case',
        'bundleset in another case',
        'bundleset path',
        'bundleset',
        'bundleset with a trailing slash',
        'PDS4 bundleset in another case',
        'New Horizons bundleset',
        'shorthands in mixed case',
    ],
)
def test_an_exclusion_names_the_bundles_its_descriptors_select(
    resolve: _Resolve, exclude: str, expected: set[str]
) -> None:
    """``--exclude-bundles`` holds descriptors, each naming the ids it would select."""
    resolved = resolve(*_SELECTED, exclude=exclude)
    assert resolved.excluded == frozenset(expected)
    assert _ids(resolved) == [bundle for bundle in _SELECTED_IDS if bundle not in expected]


def test_each_excluded_bundle_is_logged(resolve: _Resolve) -> None:
    """A bundleset excluded is logged as its bundles, each once."""
    resolved = resolve('VG_28xx', 'vg_2802', exclude='vg_28xx')
    assert resolved.messages_at('info') == [
        'Excluding bundle: VG_2801',
        'Excluding bundle: VG_2802',
        'Excluding bundle: VG_2803',
        'Excluding bundle: VG_2810',
    ]


def test_an_exclusion_of_a_bundle_named_as_its_bundleset_names_the_bundle(
    resolve: _Resolve,
) -> None:
    """The name resolves to the bundleset, which stands for its one bundle of that name."""
    name = 'cassini_uvis_solarocc_beckerjarmak2023'
    assert _ids(resolve(name)) == [name]
    resolved = resolve(name, exclude=name.upper())
    assert resolved.excluded == frozenset({name})
    assert _ids(resolved) == []


@pytest.mark.parametrize(
    ('exclude', 'fatal'),
    [
        (
            'VG_2801, VG_2802,VG_28O2',
            ['Bad bundle descriptor  VG_2802', 'Bad bundle descriptor VG_28O2'],
        ),
        ('COISS_2055/data', ['Bundle descriptor not a bundle or bundleset: COISS_2055/data']),
        (
            'volumes/COISS_2xxx/COISS_2055/nodir',
            [
                'Bundle descriptor not a bundle or bundleset: volumes/COISS_2xxx/COISS_2055/nodir',
                'Bundle descriptor not found: volumes/COISS_2xxx/COISS_2055/nodir',
            ],
        ),
    ],
    ids=['spaced and mistyped', 'inside a bundle', 'not found'],
)
def test_a_bad_exclusion_ends_the_run_and_every_one_is_logged(
    resolve: _Resolve, exclude: str, fatal: list[str]
) -> None:
    """An exclusion that names no bundle or bundleset is refused, never kept as typed."""
    resolved = resolve('COISS_2055,VG_28xx', exclude=exclude)
    assert resolved.excluded is None
    assert resolved.messages_at('fatal', of_exclusions=True) == fatal
    assert resolved.bundle_ids is None
    assert resolved.messages_at('fatal') == fatal


def test_a_bad_exclusion_ends_the_run_when_no_bundle_is_named(resolve: _Resolve) -> None:
    """A ``--join`` naming no bundle has its exclusions validated all the same."""
    resolved = resolve(exclude='NO_SUCH', join=True)
    assert resolved.bundle_ids is None
    assert resolved.messages_at('fatal') == ['Bad bundle descriptor NO_SUCH']


def test_an_invocation_acting_on_no_bundle_does_not_apply_the_exclusion(
    resolve: _Resolve,
) -> None:
    """One that names no bundle, joins no queue and imports nothing, such as an erase or
    ``--finalize``, yields nothing and does not apply ``--exclude-bundles``; `opus_import.cli`
    has validated it before (`bundle_descriptors.validate_descriptors`)."""
    resolved = resolve(exclude='NO_SUCH')
    assert _ids(resolved) == []
    assert resolved.logged == ()


@pytest.mark.parametrize(
    ('arguments', 'acts'),
    [
        ([], False),
        (['--finalize'], False),
        (['--scorched-earth', '--yes'], False),
        (['--validate'], False),
        (['--delete-bundles'], False),
        (['--import-dictionary'], False),
        (['COISS_2055'], True),
        (['--delete-bundles', 'COISS_2055'], True),
        (['--register-bundles', 'COISS_2055'], True),
        (['--requeue', 'COISS_2055'], True),
        (['--join'], True),
        (['--import'], True),
        (['--do-it-all'], True),
    ],
    ids=str,
)
def test_an_invocation_acts_on_bundles_when_it_names_joins_or_imports(
    arguments: list[str], acts: bool
) -> None:
    """``--import`` names no bundle on an append that only resumes, and still acts."""
    args = cli._create_argument_parser().parse_args(arguments)
    cli.expand_aggregate_options(args)
    assert bundle_descriptors.uses_bundles(args) is acts


#: Bundle ids and paths the mini-holdings do not hold, each of which pdsfile answers with
#: the bundleset it would belong to, and what it offers.
_MISSING_BUNDLES = [
    ('VG_2899', 'volumes/VG_28xx'),
    ('vg_2899', 'volumes/VG_28xx'),
    ('volumes/VG_28xx/VG_2899', 'volumes/VG_28xx'),
    ('metadata/VG_28xx/VG_2899', 'metadata/VG_28xx'),
    ('GO_0099', 'volumes/GO_0xxx'),
    ('COISS_2099', 'volumes/COISS_2xxx'),
    ('COISS_2xxx/COISS_2099', 'volumes/COISS_2xxx'),
]


@pytest.mark.parametrize(('typed', 'offered'), _MISSING_BUNDLES, ids=str)
def test_a_bundle_the_holdings_lack_is_refused_not_taken_as_its_bundleset(
    resolve: _Resolve, typed: str, offered: str
) -> None:
    """Selected, it would import, or with ``--delete-bundles`` delete, the whole set."""
    resolved = resolve(typed)
    assert resolved.bundle_ids is None
    assert resolved.messages_at('fatal') == [
        f'Bundle descriptor names nothing in the holdings: {typed} (pdsfile offers {offered})'
    ]


@pytest.mark.parametrize(('typed', 'offered'), _MISSING_BUNDLES, ids=str)
def test_an_exclusion_of_a_bundle_the_holdings_lack_is_refused(
    resolve: _Resolve, typed: str, offered: str
) -> None:
    """Excluded, it would leave out every bundle of the set it is answered with."""
    resolved = resolve('VG_28xx,GO_0011,COISS_2055', exclude=typed)
    assert resolved.excluded is None
    assert resolved.bundle_ids is None
    assert resolved.messages_at('fatal') == [
        f'Bundle descriptor names nothing in the holdings: {typed} (pdsfile offers {offered})'
    ]


@pytest.mark.parametrize(
    ('typed', 'expected'),
    [
        ('VG_28xx/', ['VG_2801', 'VG_2802', 'VG_2803', 'VG_2810']),
        ('VG_2801/', ['VG_2801']),
        ('volumes-VG_28xx', ['VG_2801', 'VG_2802', 'VG_2803', 'VG_2810']),
        ('metadata/VG_28xx', ['VG_2801', 'VG_2802', 'VG_2803', 'VG_2810']),
        ('metadata/VG_28xx/VG_2801', ['VG_2801']),
        ('VG_2801_metadata', ['VG_2801']),
        ('VG_2801_previews', ['VG_2801']),
        ('holdings/volumes/VG_28xx/VG_2801', ['VG_2801']),
        ('CASSINI_UVIS_SOLAROCC_BECKERJARMAK2023', ['cassini_uvis_solarocc_beckerjarmak2023']),
        (
            'cassini_uvis_solarocc_beckerjarmak2023/cassini_uvis_solarocc_beckerjarmak2023',
            ['cassini_uvis_solarocc_beckerjarmak2023'],
        ),
    ],
    ids=str,
)
def test_every_spelling_that_names_the_answer_names_it(
    resolve: _Resolve, typed: str, expected: list[str]
) -> None:
    """A trailing slash, another case, a category in front or joined by a hyphen, a voltype
    word after a bundle, a ``holdings`` prefix: each ends in the name pdsfile's answer
    carries. The PDS4 bundle named like its bundleset is answered with the bundleset,
    which stands for it."""
    assert _ids(resolve(typed)) == expected


@pytest.mark.parametrize(
    ('typed', 'expected'),
    [
        ('VG_28xx_peer_review', ['VG_2801', 'VG_2802', 'VG_2803', 'VG_2810']),
        ('VG_2801_peer_review', ['VG_2801']),
        (
            'cassini_uvis_solarocc_beckerjarmak2023_v2',
            ['cassini_uvis_solarocc_beckerjarmak2023'],
        ),
    ],
    ids=str,
)
def test_a_version_the_holdings_lack_is_answered_with_the_version_they_have(
    resolve: _Resolve, typed: str, expected: list[str]
) -> None:
    """pdsfile answers under the same name, so the name check takes the answer."""
    assert _ids(resolve(typed)) == expected


class _Answer:
    """A stand-in for pdsfile's answer: a bundle, or a bundleset when `bundle` is empty."""

    def __init__(self, bundleset: str, bundle: str = '') -> None:
        self.bundleset = bundleset
        self.bundlename = bundle
        self.is_bundle_dir = bool(bundle)


#: Descriptors with pdsfile's answer to each on the real holdings, and whether the answer
#: is named in the descriptor.
_ANSWERS = [
    ('GO_0xxx/v1', _Answer('GO_0xxx'), True),
    ('GO_0xxx/v1.0/', _Answer('GO_0xxx'), True),
    ('v1/GO_0xxx', _Answer('GO_0xxx'), True),
    ('volumes-GO_0xxx_v1', _Answer('GO_0xxx'), True),
    ('metadata/CORSS_8xxx/v1', _Answer('CORSS_8xxx'), True),
    ('GO_0xxx/v1/GO_0017', _Answer('GO_0xxx', 'GO_0017'), True),
    ('GO_0017_v1', _Answer('GO_0xxx', 'GO_0017'), True),
    ('coiss_0011_V1', _Answer('COISS_0xxx', 'COISS_0011'), True),
    ('peer_review/VGIRIS_xxxx', _Answer('VGIRIS_xxxx'), True),
    ('v1/cassini_iss_cruise', _Answer('cassini_iss', 'cassini_iss_cruise'), True),
    ('VG_2899', _Answer('VG_28xx'), False),
    ('archives/ASTROM_xxxx/ASTROM_0001', _Answer('ASTROM_xxxx'), False),
    ('metadata/COCIRS_0xxx/COCIRS_0010', _Answer('COCIRS_0xxx'), False),
]


@pytest.mark.parametrize(
    ('typed', 'found', 'named'), _ANSWERS, ids=[typed for typed, _, _ in _ANSWERS]
)
def test_an_answer_is_taken_when_its_name_is_in_the_last_component(
    typed: str, found: _Answer, named: bool
) -> None:
    """A version as the last component gives way to the component before it; a set
    answered for a bundle, or for an archive or checksum path to one, is not named."""
    assert bundle_descriptors._names_answer(typed, cast('pdsfile.PdsFile', found)) is named


def test_bad_selections_and_exclusions_are_all_logged(resolve: _Resolve) -> None:
    """One run reports every bad descriptor on both sides, the selected ones first."""
    resolved = resolve('NO_SUCH', exclude='ALSO_MISSING')
    assert resolved.bundle_ids is None
    assert resolved.messages_at('fatal') == [
        'Bad bundle descriptor NO_SUCH',
        'Bad bundle descriptor ALSO_MISSING',
    ]


@pytest.mark.parametrize('descriptor', ['COISS_2055/data', 'NO_SUCH'], ids=str)
def test_an_invalid_descriptor_is_refused_though_it_is_also_excluded(
    resolve: _Resolve, descriptor: str
) -> None:
    """Excluding a descriptor does not exempt it from validation, on either side."""
    resolved = resolve(descriptor, exclude=descriptor)
    assert resolved.bundle_ids is None
    assert len(resolved.messages_at('fatal')) == 2


@pytest.mark.parametrize(
    ('descriptor', 'expected'),
    [('COISS_2055', ['COISS_2055']), ('VG_28xx', ['VG_2801', 'VG_2802', 'VG_2803', 'VG_2810'])],
    ids=str,
)
def test_a_descriptor_that_is_itself_excluded_names_no_bundle(
    resolve: _Resolve, descriptor: str, expected: list[str]
) -> None:
    """Each of its bundles is excluded, and logged as excluded."""
    resolved = resolve(descriptor, exclude=descriptor)
    assert _ids(resolved) == []
    assert resolved.messages_at('info') == [f'Excluding bundle: {bundle}' for bundle in expected]


@pytest.mark.parametrize('exclude', [None, ''], ids=['absent', 'empty'])
def test_no_exclusion_excludes_nothing(resolve: _Resolve, exclude: str | None) -> None:
    """Without ``--exclude-bundles``, or with it empty, the set is empty."""
    assert resolve(exclude=exclude).excluded == frozenset()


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


def _hang(connection: Any) -> None:
    """Read one request and never answer it, as a child stuck in pdsfile would."""
    connection.recv()
    threading.Event().wait()


def test_a_child_that_does_not_answer_is_stopped_and_the_test_fails() -> None:
    """A hung child fails the test that asked, and is gone afterwards."""
    child = _Child(_hang, (), 1)
    with pytest.raises(pytest.fail.Exception, match='gave no answer in 1 s'):
        child.ask(([], None, False))
    assert not child._process.is_alive()


#: Archive and checksum spellings of ``VG_28xx``, each answered with a directory whose
#: every file has a dot in its name, and the directory pdsfile offers.
_NO_BUNDLE = [
    ('VG_28xx.tar.gz', 'archives-volumes/VG_28xx'),
    ('archives/VG_28xx', 'archives-volumes/VG_28xx'),
    ('VG_28xx_md5.txt', 'checksums-volumes/VG_28xx'),
    ('checksums/VG_28xx', 'checksums-volumes/VG_28xx'),
]


@pytest.mark.parametrize(('typed', 'offered'), _NO_BUNDLE, ids=str)
def test_a_selection_that_stands_for_no_bundle_is_refused(
    resolve: _Resolve, typed: str, offered: str
) -> None:
    """Selected, or given to ``opus_import_all --sets``, which hands it to the
    registration as a selection, it would register nothing, after an erase."""
    resolved = resolve(typed)
    assert resolved.bundle_ids is None
    assert resolved.messages_at('fatal') == [
        f'Bundle descriptor names no bundle: {typed} (pdsfile offers {offered})'
    ]


@pytest.mark.parametrize(('typed', 'offered'), _NO_BUNDLE, ids=str)
def test_an_exclusion_that_stands_for_no_bundle_is_refused(
    resolve: _Resolve, typed: str, offered: str
) -> None:
    """Excluded, it would leave nothing out without saying so."""
    resolved = resolve('VG_28xx', exclude=typed)
    assert resolved.excluded is None
    assert resolved.bundle_ids is None
    assert resolved.messages_at('fatal') == [
        f'Bundle descriptor names no bundle: {typed} (pdsfile offers {offered})'
    ]
