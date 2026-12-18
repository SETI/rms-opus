"""The rule that spells each step of the measured sequence from a side's own help."""

import os
import subprocess  # nosec B404 - the test builds a scratch git repository
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

from benchmarks.sides import (
    MEASURED_PACKAGES,
    Side,
    SideError,
    Spelling,
    listed_options,
    measured_side,
    require_no_pythonpath,
)
from opus_import import cli

#: Help text of a side from the harness's first commit's shape.
OLD_HELP = """
  --do-all-import   Perform all import functions
  --import          Perform an import
  --cleanup-aux-tables
  --drop-cache-tables
  --validate-perm   Perform validation
  --drop-permanent-tables  requires --scorched-earth
  --scorched-earth
  --timing-json PATH
"""

#: Help text of a side after every rename the plan names.
NEW_HELP = """
  --import          Import bundles into the permanent tables
  --finalize
  --reset-search-tables
  --validate
  --scorched-earth  Erase everything; needs --yes
  --yes
  --write-schema-version
  --timing-json PATH
"""


def test_an_option_is_listed_only_as_a_whole_token() -> None:
    """``--validate`` is not found inside ``--validate-perm``."""
    assert listed_options('  --validate-perm  check it') == frozenset({'--validate-perm'})


def test_an_option_followed_by_punctuation_is_listed() -> None:
    """A comma or a closing bracket ends a token as a space does."""
    assert listed_options('[--yes], --finalize.') == frozenset({'--yes', '--finalize'})


def test_a_side_with_the_first_commits_options_is_spelled_with_them() -> None:
    """Each fallback is chosen when the newer option is absent."""
    spelling = Spelling.from_help(OLD_HELP)
    assert spelling == Spelling(
        erase=('--drop-permanent-tables', '--scorched-earth'),
        bundle_import='--do-all-import',
        finalize='--cleanup-aux-tables',
        reset_search_tables='--drop-cache-tables',
        validate='--validate-perm',
        write_schema_version=(),
        timing_json='--timing-json',
        skipped_steps=('write_schema_version',),
    )


def test_a_side_with_the_renamed_options_is_spelled_with_them() -> None:
    """Each newer option is chosen once the side lists it."""
    spelling = Spelling.from_help(NEW_HELP)
    assert spelling == Spelling(
        erase=('--scorched-earth', '--yes'),
        bundle_import='--import',
        finalize='--finalize',
        reset_search_tables='--reset-search-tables',
        validate='--validate',
        write_schema_version=('--write-schema-version',),
        timing_json='--timing-json',
        skipped_steps=(),
    )


def test_a_side_without_timings_skips_them() -> None:
    """No ``--timing-json`` means no timing options and a named skipped step."""
    spelling = Spelling.from_help(OLD_HELP.replace('--timing-json PATH', ''))
    assert spelling.timing_args(Path('t.json')) == ()
    assert 'timing_json' in spelling.skipped_steps


def test_timing_options_name_the_file() -> None:
    """The option and the path go on the command line together."""
    assert Spelling.from_help(OLD_HELP).timing_args(Path('t.json')) == ('--timing-json', 't.json')


@pytest.mark.parametrize(
    ('field', 'expected'),
    [
        ('bundle_import', '--import'),
        ('finalize', '--finalize'),
        ('reset_search_tables', '--reset-search-tables'),
        ('validate', '--validate'),
        ('erase', ('--scorched-earth', '--yes')),
        ('timing_json', '--timing-json'),
        ('register_bundles', '--register-bundles'),
        ('join', '--join'),
        ('carry_over', '--carry-over-sessions-from'),
        ('begin_generation', '--begin-generation'),
    ],
)
def test_this_checkouts_own_help_is_spelled_as_expected(field: str, expected: object) -> None:
    """The rule applied to the import's real help gives the options this tree has."""
    spelling = Spelling.from_help(cli._create_argument_parser().format_help())
    assert getattr(spelling, field) == expected


@pytest.mark.parametrize(
    ('help_text', 'arguments', 'expected'),
    [
        (OLD_HELP, ['--drop-permanent-tables', '--scorched-earth'], 'erase'),
        (NEW_HELP, ['--scorched-earth', '--yes', '--timing-json', 't.json'], 'erase'),
        (
            OLD_HELP,
            ['--do-all-import', '--timing-json', 't.json', 'COISS_2002'],
            'bundle_import:COISS_2002',
        ),
        (NEW_HELP, ['--import', 'COISS_2002'], 'bundle_import:COISS_2002'),
        (OLD_HELP, ['--cleanup-aux-tables'], 'finalize'),
        (NEW_HELP, ['--finalize'], 'finalize'),
        (OLD_HELP, ['--import-dictionary'], 'import_dictionary'),
        (OLD_HELP, ['manage.py', 'migrate'], 'migrate'),
        (OLD_HELP, ['--validate-perm'], 'validate'),
        (NEW_HELP, ['--validate'], 'validate'),
        (NEW_HELP, ['--write-schema-version'], 'write_schema_version'),
        (OLD_HELP, ['--drop-cache-tables'], 'reset_search_tables'),
        (OLD_HELP, ['--update-mult-info', '--timing-json', 't.json'], '--update-mult-info'),
        (
            NEW_HELP + ' --register-bundles --join',
            ['--register-bundles', '--timing-json', 't.json', 'COISS'],
            'register_bundles',
        ),
        (NEW_HELP + ' --register-bundles --join', ['--join'], 'join'),
        (NEW_HELP, ['--begin-generation', '--timing-json', 't.json'], 'begin_generation'),
        (NEW_HELP, ['--delete-bundles', 'COISS_2002'], 'delete_bundles'),
        (NEW_HELP, ['--switch-generation'], 'switch_generation'),
        (NEW_HELP, ['--purge-generations'], 'purge_generations'),
    ],
)
def test_an_invocation_is_named_by_its_role_on_either_side(
    help_text: str, arguments: list[str], expected: str
) -> None:
    """A step two sides spell differently gets one name, so their metrics line up."""
    assert Spelling.from_help(help_text).role(arguments) == expected


def _git(root: Path, *arguments: str) -> None:
    """Run git in a scratch repository, failing the test if it fails."""
    subprocess.run(  # nosec B603 B607 - git, with the test's own arguments
        ['git', '-C', str(root), *arguments],
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize(
    ('path', 'dirty'),
    [
        ('src/new_module.py', True),
        ('docs/notes.txt', False),
    ],
)
def test_only_an_untracked_file_under_src_makes_the_checkout_dirty(
    tmp_path: Path, path: str, dirty: bool
) -> None:
    """The editable install imports a new file under src/; a stray file elsewhere does not."""
    _git(tmp_path, 'init', '-q')
    (tmp_path / 'README').write_text('x\n')
    _git(tmp_path, 'add', 'README')
    _git(tmp_path, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'x')
    side = Side(Path(sys.executable), tmp_path)
    assert side.environment()['git_dirty'] is False
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_text('x\n')
    assert side.environment()['git_dirty'] is dirty


def test_a_set_pythonpath_is_refused() -> None:
    """Both sides would import the checkout it names, whatever commit each records."""
    with pytest.raises(SideError, match='unset PYTHONPATH'):
        require_no_pythonpath({'PYTHONPATH': '/some/checkout/src'})
    require_no_pythonpath({'PYTHONPATH': ''})
    require_no_pythonpath({})


def test_a_side_without_the_queue_has_no_registration_or_importer() -> None:
    """A side older than the queue is measured in one process, so neither is named."""
    spelling = Spelling.from_help(NEW_HELP)
    assert spelling.register_bundles is None
    assert spelling.join is None
    assert spelling.carry_over is None
    assert spelling.role(['--join']) == '--join'


def test_this_checkouts_web_application_has_warm_search() -> None:
    """The probe finds the command in this tree, through this interpreter."""
    assert Side(Path(sys.executable), Path.cwd()).has_warm_search() is True


def test_a_side_without_the_command_is_told_apart(tmp_path: Path) -> None:
    """An interpreter without the side's packages (no site directory) reports it absent."""
    fake = tmp_path / 'python'
    fake.write_text(f'#!/bin/sh\nexec {sys.executable} -I -S -c "$3"\n')
    fake.chmod(0o755)
    assert Side(fake, tmp_path).has_warm_search() is False


def test_a_side_lists_the_start_of_a_generation_or_not() -> None:
    """Only a side whose help lists it can update a schema in a generation."""
    assert Spelling.from_help(NEW_HELP).begin_generation is None
    assert Spelling.from_help(NEW_HELP + ' --begin-generation').begin_generation == (
        '--begin-generation'
    )


def _found_at(monkeypatch: pytest.MonkeyPatch, origins: dict[str, str | None]) -> None:
    """Have every side's probe answer that it finds the packages where `origins` says.

    Parameters:
        monkeypatch: The test's monkeypatch.
        origins: Each package's directory, or None for one not found.
    """

    def probe(side: Side, arguments: list[str], *, env: Mapping[str, str]) -> object:
        """Answer the origins question with `origins`."""
        assert arguments == ['origins', *MEASURED_PACKAGES]
        return origins

    monkeypatch.setattr(Side, 'probe', probe)


def test_the_probe_names_where_the_interpreter_finds_each_package() -> None:
    """The directory of each package's ``__init__.py``, and null for one it lacks."""
    origins = Side(Path(sys.executable), Path.cwd()).probe(
        ['origins', *MEASURED_PACKAGES, 'no_such_package_anywhere'], env=os.environ
    )
    assert [Path(origins[name]).name for name in MEASURED_PACKAGES] == list(MEASURED_PACKAGES)
    assert origins['no_such_package_anywhere'] is None


def test_an_interpreter_with_another_checkout_installed_is_refused(tmp_path: Path) -> None:
    """This interpreter imports the packages from a checkout, never from an empty one."""
    with pytest.raises(SideError) as refused:
        Side(Path(sys.executable), tmp_path).require_own_code()
    message = str(refused.value)
    assert all(f'{name} from ' in message for name in MEASURED_PACKAGES)
    assert f'not both from {tmp_path / "src"}' in message


def test_an_interpreter_with_the_checkout_installed_is_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each package under the checkout's src passes, through a link to the checkout too."""
    checkout = tmp_path / 'checkout'
    _found_at(monkeypatch, {name: str(checkout / 'src' / name) for name in MEASURED_PACKAGES})
    (checkout / 'src').mkdir(parents=True)
    Side(Path(sys.executable), checkout).require_own_code()
    (tmp_path / 'link').symlink_to(checkout)
    Side(Path(sys.executable), tmp_path / 'link').require_own_code()


@pytest.mark.parametrize('shadow', ['opus_app.py', 'opus_import/__init__.py'])
def test_a_measured_package_at_the_checkout_s_root_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shadow: str
) -> None:
    """A command run as a module from the root would import it in place of src's."""
    _found_at(monkeypatch, {name: str(tmp_path / 'src' / name) for name in MEASURED_PACKAGES})
    (tmp_path / shadow).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / shadow).write_text('', encoding='utf-8')
    with pytest.raises(SideError, match=f'holds {shadow.split(".")[0].split("/")[0]} at its root'):
        Side(Path(sys.executable), tmp_path).require_own_code()


def test_a_package_from_elsewhere_or_missing_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One package outside the checkout, or not found at all, refuses the side."""
    source = tmp_path / 'src'
    _found_at(monkeypatch, {'opus_app': str(source / 'opus_app'), 'opus_import': '/elsewhere'})
    with pytest.raises(SideError, match='opus_import from /elsewhere'):
        Side(Path(sys.executable), tmp_path).require_own_code()
    _found_at(monkeypatch, {'opus_app': str(source / 'opus_app'), 'opus_import': None})
    with pytest.raises(SideError, match='no opus_import'):
        Side(Path(sys.executable), tmp_path).require_own_code()


def test_a_command_exits_naming_where_its_side_imports_from(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``measured_side`` turns the refusal into the command's exit message."""
    _found_at(monkeypatch, dict.fromkeys(MEASURED_PACKAGES, '/other/checkout/src/pkg'))
    with pytest.raises(SystemExit, match='/other/checkout/src/pkg'):
        measured_side(Path('venv/bin/python'), tmp_path)
    _found_at(monkeypatch, {name: str(tmp_path / 'src' / name) for name in MEASURED_PACKAGES})
    side = measured_side(Path('venv/bin/python'), tmp_path)
    assert side.python == Path.cwd() / 'venv/bin/python'
    assert side.repo_root == tmp_path.resolve()
