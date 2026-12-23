"""Tests for the check that a deploy or an update reads the database server it serves from.

``check_served_database`` in ``_promote_steps.sh`` compares the deployed installation's
``opus.toml`` with ``deploy.env``'s brand and, on PostgreSQL, its database. The function
is called directly with the file in each form, and the three scripts that call it run
through `run_deploy`, whose stand-in ``deploy.env`` names MySQL unless told otherwise.
"""

from __future__ import annotations

import shlex
import subprocess  # nosec B404
from typing import TYPE_CHECKING

import pytest

from opus_deploy import scripts

from .conftest import BASH, run_deploy

if TYPE_CHECKING:
    from pathlib import Path

#: The steps, inside the packaged chain.
_STEPS = 'import_and_deploy/_promote_steps.sh'

#: deploy.env's settings for a PostgreSQL server whose OPUS database is ``opus``.
_POSTGRESQL = {'OPUS_DB_BRAND': 'PostgreSQL', 'OPUS_DB_DATABASE': 'opus'}

#: The deployed ``opus.toml``'s keys for an installation serving from that database.
_SERVED_POSTGRESQL = {'brand': 'PostgreSQL', 'database': 'opus'}


def _check(tmp_path: Path, deployed: str | None, brand: str, database: str) -> tuple[int, str]:
    """Source the steps and check a deployed ``opus.toml`` against deploy.env's settings.

    Parameters:
        tmp_path: A scratch directory.
        deployed: The deployed ``opus.toml``'s text, or None for no file.
        brand: ``OPUS_DB_BRAND``, as the deploy.env reader exports it.
        database: ``OPUS_DB_DATABASE``, as the deploy.env reader exports it.

    Returns:
        The function's status, and everything it printed.
    """
    chain = tmp_path / 'chain'
    scripts.write_scripts(chain)
    toml = tmp_path / 'opus.toml'
    if deployed is not None:
        toml.write_text(deployed, encoding='utf-8')
    assert BASH is not None
    finished = subprocess.run(  # nosec B603 - bash and the packaged file
        [
            BASH,
            '-c',
            f'set -e; source {shlex.quote(str(chain / _STEPS))}; '
            f'check_served_database {shlex.quote(str(toml))}',
        ],
        env={'PATH': '/usr/bin:/bin', 'OPUS_DB_BRAND': brand, 'OPUS_DB_DATABASE': database},
        capture_output=True,
        text=True,
        check=False,
    )
    return finished.returncode, finished.stdout + finished.stderr


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(
    ('deployed', 'brand', 'database'),
    [
        (None, 'PostgreSQL', 'opus'),
        ('schema = "served"\n', 'MySQL', ''),
        ('[database]\nbrand = "MySQL"\ndatabase = ""\nschema = "served"\n', 'MySQL', ''),
        ('[database]\nbrand = "PostgreSQL"\ndatabase = "opus"\n', 'PostgreSQL', 'opus'),
        (
            '[database]\nbrand = "PostgreSQL"\ndatabase = "opus \\"served\\" \\\\ db"\n',
            'PostgreSQL',
            'opus "served" \\ db',
        ),
    ],
    ids=[
        'first-deploy',
        'no-brand-is-mysql',
        'mysql',
        'postgresql-same-database',
        'postgresql-same-escaped-database',
    ],
)
def test_the_server_being_served_from_passes(
    tmp_path: Path, deployed: str | None, brand: str, database: str
) -> None:
    """No file, as on a first deploy, or the brand and database deploy.env names."""
    status, output = _check(tmp_path, deployed, brand, database)
    assert status == 0, output
    assert output == ''


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(
    ('deployed', 'brand', 'database', 'served', 'named'),
    [
        ('schema = "served"\n', 'PostgreSQL', 'opus', 'MySQL', 'PostgreSQL, database opus'),
        (
            'brand = "PostgreSQL"\ndatabase = "opus"\n',
            'MySQL',
            '',
            'PostgreSQL, database opus',
            'MySQL.',
        ),
        (
            'brand = "PostgreSQL"\ndatabase = "opus_old"\n',
            'PostgreSQL',
            'opus',
            'PostgreSQL, database opus_old',
            'PostgreSQL, database opus',
        ),
        (
            'brand = "PostgreSQL"\ndatabase = "opus \\"served\\" db"\n',
            'PostgreSQL',
            'opus \\"served\\" db',
            'PostgreSQL, database opus \\"served\\" db',
            'PostgreSQL, database opus \\"served\\" db',
        ),
    ],
    ids=[
        'mysql-to-postgresql',
        'postgresql-to-mysql',
        'another-postgresql-database',
        'a-database-spelled-as-the-file-escapes-it',
    ],
)
def test_another_server_or_database_is_refused(
    tmp_path: Path, deployed: str, brand: str, database: str, served: str, named: str
) -> None:
    """The refusal names what the installation reads and what deploy.env names."""
    status, output = _check(tmp_path, deployed, brand, database)
    assert status == 1
    assert f'the installation being served reads {served},' in output
    assert f'deploy.env names {named}' in output


@pytest.mark.skipif(BASH is None, reason='needs bash')
def test_the_refusal_names_an_installation_root_of_its_own_as_the_way_forward(
    tmp_path: Path,
) -> None:
    """Another brand or database is deployed into an installation root of its own, and
    the sessions and carts stay where they are."""
    status, output = _check(tmp_path, 'schema = "served"\n', 'PostgreSQL', 'opus')
    assert status == 1
    assert ' '.join(output.split()).endswith(
        'An installation of another brand or database is deployed into an installation '
        'root of its own: a copy of the deploy scripts whose deploy.env names another '
        'OPUS_DIR. Sessions and carts are not carried between brands or databases.'
    )


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(
    ('script', 'arguments', 'message'),
    [
        (
            'import_and_deploy/deploy_new_code_and_database.sh',
            ('opus_new',),
            'nothing was built or switched',
        ),
        ('import_and_deploy/deploy_new_code_only.sh', (), 'is not where deploy.env would'),
        (
            'import_and_deploy/_run_incremental_opus_update.sh',
            ('COISS_2001',),
            'nothing was changed',
        ),
    ],
    ids=['code-and-database', 'code-only', 'incremental-update'],
)
def test_a_deploy_to_another_brand_stops_before_it_runs_anything(
    tmp_path: Path, script: str, arguments: tuple[str, ...], message: str
) -> None:
    """A site served from MySQL and a deploy.env naming PostgreSQL: the scripts refuse
    before they import, install, migrate or switch anything."""
    status, output, ran = run_deploy(tmp_path, script, *arguments, deploy_env=_POSTGRESQL)
    assert status == 1
    assert 'the installation being served reads MySQL,' in output
    assert message in output
    assert ran == []


@pytest.mark.skipif(BASH is None, reason='needs bash')
def test_a_postgresql_site_deploys_within_its_database(tmp_path: Path) -> None:
    """The check passes for the database the site is served from, and the deploy goes
    on to its promotion as it does on MySQL."""
    status, output, ran = run_deploy(
        tmp_path,
        'import_and_deploy/deploy_new_code_and_database.sh',
        'opus_new',
        deploy_env=_POSTGRESQL,
        deployed_settings=_SERVED_POSTGRESQL,
    )
    assert status == 0, output
    assert ran[-1] == 'promote warm=true lock=held'


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('deploy_env', [{}, _POSTGRESQL], ids=['mysql', 'postgresql'])
def test_a_fresh_installation_root_deploys_the_brand_deploy_env_names(
    tmp_path: Path, deploy_env: dict[str, str]
) -> None:
    """With no installation deployed, the deploy goes on to its promotion with whatever
    brand and database deploy.env names, and carries no sessions or carts over."""
    status, output, ran = run_deploy(
        tmp_path,
        'import_and_deploy/deploy_new_code_and_database.sh',
        'opus_new',
        deploy_env=deploy_env,
        fresh_root=True,
    )
    assert status == 0, output
    assert 'Sessions and carts carried over from: (none)' in output
    assert ran[-1] == 'promote warm=true lock=held'
