"""Bundles named on the command line in another case than the holdings spell them.

The bundle registry and the observation tables hold a bundle id as the holdings spell it,
in ASCII columns, which MySQL compares without regard to case and PostgreSQL byte for
byte. A bundle typed in another case has to find its rows on both brands, so the cases
name bundles with every letter's case swapped -- ``go_0011`` for a PDS3 bundle, upper
case for a PDS4 one -- and assert what the schema holds afterwards. An exclusion is
resolved as a selection is, so the exclusion cases also name bundlesets and a shorthand,
which have to reach the registry as the bundle ids they stand for.

Each case starts from a copy of the main run's finished schema.
"""

from __future__ import annotations

import subprocess  # nosec B404
import sys
from typing import TYPE_CHECKING

import pytest

from import_tests.tools import build_run, golden_io

if TYPE_CHECKING:
    from import_tests.tools.golden_io import DatabaseCredentials


#: The PDS4 bundle the cases name. Its bundleset has another name, so the bundle is found
#: as a bundle rather than as the only child of a bundleset of the same name, as
#: ``cassini_uvis_solarocc_beckerjarmak2023`` is.
_PDS4_BUNDLE = 'uranus_occ_u14_opmt_106cm'


def _bundle(run: build_run.ImportRun, pds_version: int) -> str:
    """Return the run's first PDS3 bundle, spelled in upper case, or `_PDS4_BUNDLE`."""
    if pds_version == 4:
        assert _PDS4_BUNDLE in run.bundles
        return _PDS4_BUNDLE
    return next(bundle for bundle in run.bundles if bundle.isupper())


def _registry(credentials: DatabaseCredentials, schema: str) -> dict[str, str]:
    """Return every live registry row's bundle and state, the bundle exactly as stored."""
    rows = golden_io.query(
        credentials,
        schema,
        'SELECT bundle_id, state FROM import_bundle WHERE retired_generation IS NULL',
    )
    return {str(bundle): str(state) for bundle, state in rows}


def _rows(credentials: DatabaseCredentials, schema: str) -> dict[str, int]:
    """Return each bundle's ``obs_general`` row count, the bundle exactly as stored."""
    rows = golden_io.query(
        credentials, schema, 'SELECT bundle_id, COUNT(*) FROM obs_general GROUP BY bundle_id'
    )
    return {str(bundle): int(count) for bundle, count in rows}


def _set_state(credentials: DatabaseCredentials, schema: str, state: str, *bundles: str) -> None:
    """Put registered bundles in a state, as a stopped or failed import leaves them."""
    for bundle in bundles:
        golden_io.execute(
            credentials,
            schema,
            'UPDATE import_bundle SET state = %s WHERE bundle_id = %s',
            [state, bundle],
        )


@pytest.mark.parametrize('pds_version', [3, 4])
def test_delete_and_import_find_a_bundle_named_in_another_case(
    pds_version: int,
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
) -> None:
    """``--delete-bundles`` removes the stored bundle's rows and registry row, and
    ``--import`` loads and registers it again under the stored spelling."""
    copy = build_run.copy_run_schema(
        main_run, db_credentials, created_schemas, f'named_case_pds{pds_version}'
    )
    bundle = _bundle(main_run, pds_version)
    typed = bundle.swapcase()
    before = _rows(db_credentials, copy.schema)
    assert before[bundle] > 0

    deleted = copy.step('--delete-bundles', typed)
    assert deleted.returncode == 0, deleted.stderr
    assert bundle not in _rows(db_credentials, copy.schema)
    assert bundle not in _registry(db_credentials, copy.schema)

    imported = copy.step(*build_run.IMPORT_ARGS, typed)
    assert imported.returncode == 0, imported.stderr
    after = _rows(db_credentials, copy.schema)
    assert after.keys() == before.keys()
    assert after[bundle] > 0
    registry = _registry(db_credentials, copy.schema)
    assert registry[bundle] == 'done'
    assert typed not in registry


def test_requeue_finds_a_bundle_named_in_another_case(
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
) -> None:
    """``--requeue`` returns the failed bundle to ``pending`` and deletes its rows."""
    copy = build_run.copy_run_schema(main_run, db_credentials, created_schemas, 'requeue_case')
    bundle = _bundle(main_run, 3)
    _set_state(db_credentials, copy.schema, 'failed', bundle)

    requeued = copy.step('--requeue', bundle.swapcase())
    assert requeued.returncode == 0, requeued.stderr
    assert _registry(db_credentials, copy.schema)[bundle] == 'pending'
    assert bundle not in _rows(db_credentials, copy.schema)


def test_a_queue_importer_finds_bundles_named_and_excluded_in_another_case(
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
) -> None:
    """``--join`` claims only the bundle it names, and never the one it excludes."""
    copy = build_run.copy_run_schema(main_run, db_credentials, created_schemas, 'join_case')
    named, excluded, other = main_run.bundles[:3]
    _set_state(db_credentials, copy.schema, 'pending', named, excluded, other)

    joined = copy.step('--join', named.swapcase())
    assert joined.returncode == 0, joined.stderr
    states = _registry(db_credentials, copy.schema)
    assert (states[named], states[excluded], states[other]) == ('done', 'pending', 'pending')

    joined = copy.step('--join', '--exclude-bundles', excluded.swapcase())
    assert joined.returncode == 0, joined.stderr
    states = _registry(db_credentials, copy.schema)
    assert (states[named], states[excluded], states[other]) == ('done', 'pending', 'done')


#: The bundles of the fixture's ``VG_28xx`` bundleset, as the holdings spell them.
_VOYAGER_BUNDLES = ['VG_2801', 'VG_2802', 'VG_2803', 'VG_2810']


def test_a_queue_importer_never_claims_the_bundles_of_an_excluded_bundleset(
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
) -> None:
    """``--join --exclude-bundles`` naming bundlesets, a PDS3 one as the holdings spell it
    and a PDS4 one in another case, keeps the importer off every bundle of each."""
    copy = build_run.copy_run_schema(main_run, db_credentials, created_schemas, 'join_set')
    excluded = [*_VOYAGER_BUNDLES, _PDS4_BUNDLE]
    other = 'GO_0011'
    _set_state(db_credentials, copy.schema, 'pending', *excluded, other)

    joined = copy.step('--join', '--exclude-bundles', 'VG_28xx,URANUS_OCCS_EARTHBASED')
    assert joined.returncode == 0, joined.stderr
    states = _registry(db_credentials, copy.schema)
    assert [states[bundle] for bundle in excluded] == ['pending'] * len(excluded)
    assert states[other] == 'done'


def test_delete_keeps_the_bundles_excluded_by_a_shorthand_and_in_another_case(
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
) -> None:
    """``--delete-bundles`` of a bundleset leaves the rows and registry rows of the bundles
    ``--exclude-bundles`` names, here by the ``VGPPS`` shorthand in lower case and by a
    bundle id in mixed case."""
    copy = build_run.copy_run_schema(main_run, db_credentials, created_schemas, 'delete_excl')
    before = _rows(db_credentials, copy.schema)
    assert [bundle for bundle in _VOYAGER_BUNDLES if bundle in before] == _VOYAGER_BUNDLES

    deleted = copy.step('--delete-bundles', 'vg_28xx', '--exclude-bundles', 'vgpps,Vg_2802')
    assert deleted.returncode == 0, deleted.stderr
    rows = _rows(db_credentials, copy.schema)
    assert [bundle for bundle in _VOYAGER_BUNDLES if bundle in rows] == ['VG_2801', 'VG_2802']
    registry = _registry(db_credentials, copy.schema)
    assert [bundle for bundle in _VOYAGER_BUNDLES if bundle in registry] == [
        'VG_2801',
        'VG_2802',
    ]


def test_an_append_leaves_the_unfinished_bundles_it_excludes(
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
) -> None:
    """An append resumes the registry's unfinished bundles except the ones
    ``--exclude-bundles`` names, here by the ``VGPPS`` shorthand in lower case and by a
    bundle id in mixed case: those keep their state and their rows, and the log names
    them apart from the bundles resumed."""
    copy = build_run.copy_run_schema(main_run, db_credentials, created_schemas, 'resume_excl')
    _set_state(db_credentials, copy.schema, 'failed', 'VG_2801', 'VG_2803')
    _set_state(db_credentials, copy.schema, 'pending', 'VG_2802')
    before = _rows(db_credentials, copy.schema)

    appended = copy.step(*build_run.IMPORT_ARGS, 'GO_0011', '--exclude-bundles', 'vgpps,Vg_2802')
    assert appended.returncode == 0, appended.stderr
    states = _registry(db_credentials, copy.schema)
    assert [states[bundle] for bundle in _VOYAGER_BUNDLES] == ['failed', 'pending', 'done', 'done']
    assert states['GO_0011'] == 'done'
    rows = _rows(db_credentials, copy.schema)
    assert [rows[bundle] for bundle in ('VG_2801', 'VG_2802')] == [
        before['VG_2801'],
        before['VG_2802'],
    ]
    assert 'Resuming the unfinished bundles of an earlier append: VG_2803' in appended.stdout
    assert (
        'Leaving the unfinished bundles --exclude-bundles names: VG_2801, VG_2802'
        in appended.stdout
    )


#: ``opus_import_all`` erasing, given a bundle id the holdings lack: excluded, or as the
#: only set to register.
_ERASE_WITH_A_MISTYPED_DESCRIPTOR = {
    'excluded': ['--exclude-bundles', 'VG_2899'],
    'registered': ['--sets', 'VG_2899'],
}


@pytest.mark.parametrize('given', list(_ERASE_WITH_A_MISTYPED_DESCRIPTOR))
def test_a_bad_descriptor_ends_a_full_import_before_its_erase(
    given: str,
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
) -> None:
    """``opus_import_all --scorched-earth`` erases in the invocation that registers, which
    refuses a bundle id the holdings lack, excluded or registered, before it opens the
    database: the run stops at that first invocation, its erase never starts, and the
    schema keeps every row and registry entry it had."""
    copy = build_run.copy_run_schema(main_run, db_credentials, created_schemas, f'all_{given}')
    rows = _rows(db_credentials, copy.schema)
    registry = _registry(db_credentials, copy.schema)

    finished = subprocess.run(  # nosec B603 - this interpreter and a fixed program
        [
            sys.executable,
            '-m',
            'opus_import.import_all',
            '--scorched-earth',
            '--yes',
            *_ERASE_WITH_A_MISTYPED_DESCRIPTOR[given],
        ],
        env=build_run.run_environment(copy.paths.config_file),
        capture_output=True,
        text=True,
        check=False,
    )
    assert finished.returncode != 0
    assert 'Bundle descriptor names nothing in the holdings: VG_2899' in finished.stdout
    assert finished.stdout.count('>>> ') == 1
    assert 'DELETING EVERY OPUS TABLE' not in finished.stdout
    assert _rows(db_credentials, copy.schema) == rows
    assert _registry(db_credentials, copy.schema) == registry
