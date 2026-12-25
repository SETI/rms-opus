"""Bundles named on the command line in another case than the holdings spell them.

The bundle registry and the observation tables hold a bundle id as the holdings spell it,
in ASCII columns, which MySQL compares without regard to case and PostgreSQL byte for
byte. A bundle typed in another case has to find its rows on both brands, so each case
names its bundle with every letter's case swapped -- ``go_0011`` for a PDS3 bundle,
upper case for a PDS4 one -- and asserts what the schema holds afterwards.

Each case starts from a copy of the main run's finished schema.
"""

from __future__ import annotations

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
