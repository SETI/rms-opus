"""Tests for the version spec every deploy script takes: a release, or a git revision.

``_version_spec.sh`` defines its functions and the repository and runs nothing else, so
it is sourced here and each function called; the deploy scripts that read a spec are run
through `run_deploy`.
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

#: The helper, inside the packaged chain.
_HELPER = 'import_and_deploy/_version_spec.sh'

#: The repository a git ref is installed from.
_REPOSITORY = 'https://github.com/SETI/rms-opus.git'

#: Specs the helper accepts, with the requirement it gives pip for each.
_ACCEPTED = [
    ('==3.25.0', 'rms-opus==3.25.0'),
    ('>=3.25', 'rms-opus>=3.25'),
    ('~=3.25.0', 'rms-opus~=3.25.0'),
    ('@main', f'rms-opus @ git+{_REPOSITORY}@main'),
    ('@review-branch', f'rms-opus @ git+{_REPOSITORY}@review-branch'),
    ('@v3.25.0', f'rms-opus @ git+{_REPOSITORY}@v3.25.0'),
    ('@feature/x_1', f'rms-opus @ git+{_REPOSITORY}@feature/x_1'),
    ('@208b19c0', f'rms-opus @ git+{_REPOSITORY}@208b19c0'),
    (f'@ git+{_REPOSITORY}@my-branch', f'rms-opus @ git+{_REPOSITORY}@my-branch'),
    (f'@git+{_REPOSITORY}@my-branch', f'rms-opus @ git+{_REPOSITORY}@my-branch'),
    (
        '@ git+https://github.com/someone/rms-opus@v3.25.0',
        'rms-opus @ git+https://github.com/someone/rms-opus@v3.25.0',
    ),
]

#: Arguments the helper refuses.
_REFUSED = [
    '3.25.0',
    'review-branch',
    '@',
    '@-x',
    '@a..b',
    '@a b',
    '@a;rm',
    'main@x',
    f'@ git+{_REPOSITORY}',
    f'@ git+{_REPOSITORY}@',
    f'@  git+{_REPOSITORY}@my-branch',
    '@ git+http://github.com/SETI/rms-opus.git@my-branch',
    f'@ git+{_REPOSITORY}@a..b',
    f'@ git+{_REPOSITORY}@a;rm',
    f'rms-opus @ git+{_REPOSITORY}@my-branch',
]


def _source(tmp_path: Path, call: str) -> tuple[int, str]:
    """Source the helper under ``set -e`` and run one line.

    Parameters:
        tmp_path: A scratch directory.
        call: The line to run after sourcing.

    Returns:
        The line's status, and everything it printed.
    """
    chain = tmp_path / 'chain'
    scripts.write_scripts(chain)
    assert BASH is not None
    finished = subprocess.run(  # nosec B603 - bash and the packaged file
        [BASH, '-c', f'set -e; source {shlex.quote(str(chain / _HELPER))}; {call}'],
        env={'PATH': '/usr/bin:/bin'},
        capture_output=True,
        text=True,
        check=False,
    )
    return finished.returncode, finished.stdout + finished.stderr


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(('spec', 'needed'), _ACCEPTED)
def test_a_spec_is_accepted_and_turned_into_what_pip_installs(
    tmp_path: Path, spec: str, needed: str
) -> None:
    """A PEP 440 specifier is appended to the name; a git ref or reference names a repository."""
    status, output = _source(
        tmp_path,
        f'is_version_spec {shlex.quote(spec)} && opus_requirement {shlex.quote(spec)}',
    )
    assert status == 0, output
    assert output.strip() == needed


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(
    ('spec', 'brand', 'needed'),
    [
        ('==3.25.0', 'MySQL', 'rms-opus[mysql]==3.25.0'),
        ('', 'MySQL', 'rms-opus[mysql]'),
        ('@main', 'MySQL', f'rms-opus[mysql] @ git+{_REPOSITORY}@main'),
        (
            '@ git+https://github.com/someone/rms-opus@v3.25.0',
            'MySQL',
            'rms-opus[mysql] @ git+https://github.com/someone/rms-opus@v3.25.0',
        ),
        ('==3.25.0', 'PostgreSQL', 'rms-opus[postgresql]==3.25.0'),
        ('', 'PostgreSQL', 'rms-opus[postgresql]'),
        ('@main', 'PostgreSQL', f'rms-opus[postgresql] @ git+{_REPOSITORY}@main'),
        (
            '@ git+https://github.com/someone/rms-opus@v3.25.0',
            'PostgreSQL',
            'rms-opus[postgresql] @ git+https://github.com/someone/rms-opus@v3.25.0',
        ),
        ('==3.25.0', '', 'rms-opus==3.25.0'),
        ('==3.25.0', 'Oracle', 'rms-opus==3.25.0'),
    ],
)
def test_an_installation_brings_its_brands_driver(
    tmp_path: Path, spec: str, brand: str, needed: str
) -> None:
    """The brand chooses the distribution's extra, which holds the driver its
    installation connects with; with no brand, or another, the requirement is the bare
    one."""
    status, output = _source(tmp_path, f'opus_requirement {shlex.quote(spec)} {shlex.quote(brand)}')
    assert status == 0, output
    assert output.strip() == needed


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize('spec', _REFUSED)
def test_anything_else_is_refused(tmp_path: Path, spec: str) -> None:
    """``check_version_spec`` names the script, the argument and both forms."""
    status, output = _source(
        tmp_path, f'check_version_spec deploy_x.sh {shlex.quote(spec)} || exit 3'
    )
    assert status == 3
    assert f"deploy_x.sh: '{spec}' is not a version spec" in output
    assert "'@my-branch'" in output


@pytest.mark.skipif(BASH is None, reason='needs bash')
def test_no_spec_is_the_newest_release(tmp_path: Path) -> None:
    """Empty passes the check, and pip is given the bare distribution."""
    status, output = _source(tmp_path, 'check_version_spec deploy_x.sh "" && opus_requirement')
    assert status == 0, output
    assert output.strip() == 'rms-opus'


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(
    ('script', 'arguments'),
    [
        ('import_and_deploy/deploy_new_code_and_database.sh', ('opus_new', 'review-branch')),
        ('import_and_deploy/deploy_new_code_only.sh', ('review-branch',)),
        ('import_and_deploy/run_full_opus_import.sh', ('review-branch',)),
        ('import_and_deploy/update_deploy_scripts.sh', ('review-branch',)),
    ],
    ids=['code-and-database', 'code-only', 'full-import', 'update-scripts'],
)
def test_a_deploy_refuses_a_mistyped_spec_before_anything_runs(
    tmp_path: Path, script: str, arguments: tuple[str, ...]
) -> None:
    """A spec without its "@" is refused by name, and nothing is run."""
    status, output, ran = run_deploy(tmp_path, script, *arguments)
    assert status == 1
    assert ran == []
    assert "'review-branch' is not a version spec" in output


@pytest.mark.skipif(BASH is None, reason='needs bash')
def test_a_deploy_takes_a_git_ref(tmp_path: Path) -> None:
    """The deploy goes on to the promotion, and says which revision it deploys."""
    status, output, ran = run_deploy(
        tmp_path, 'import_and_deploy/deploy_new_code_only.sh', '@review-branch'
    )
    assert status == 0, output
    assert ran[-1].startswith('promote ')
    assert 'Version spec: @review-branch' in output


@pytest.mark.skipif(BASH is None, reason='needs bash')
def test_a_deploy_takes_a_direct_reference(tmp_path: Path) -> None:
    """The long form deploys like the short one."""
    spec = f'@ git+{_REPOSITORY}@review-branch'
    status, output, ran = run_deploy(tmp_path, 'import_and_deploy/deploy_new_code_only.sh', spec)
    assert status == 0, output
    assert ran[-1].startswith('promote ')
    assert f'Version spec: {spec}' in output


@pytest.mark.skipif(BASH is None, reason='needs bash')
@pytest.mark.parametrize(
    ('spec', 'revision'),
    [('@review-branch', 'review-branch'), (f'@ git+{_REPOSITORY}@x', f'{_REPOSITORY}@x')],
)
def test_the_chain_check_names_the_revision(tmp_path: Path, spec: str, revision: str) -> None:
    """``_chain_version.sh`` names the revision either form gives, and the refresh."""
    chain = tmp_path / 'chain'
    scripts.write_scripts(chain)
    assert BASH is not None
    finished = subprocess.run(  # nosec B603 - bash and the packaged file
        [BASH, '-c', 'source "$IMPORT_SCRIPT_DIR/_chain_version.sh"'],
        env={
            'PATH': '/usr/bin:/bin',
            'SCRIPT_DIR': str(chain),
            'IMPORT_SCRIPT_DIR': str(chain / 'import_and_deploy'),
            'OPUS_VERSION_SPEC': spec,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    assert f'Deploying the git revision {revision}. ' in finished.stdout
    assert f'update_deploy_scripts.sh "{spec}"' in finished.stdout
