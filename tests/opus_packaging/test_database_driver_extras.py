"""Each database brand's driver is an extra of its own, and the base distribution has neither.

An installation takes the extra of the brand it runs on -- ``rms-opus[mysql]`` or
``rms-opus[postgresql]`` -- so one brand's installation never compiles or carries the
other's driver. These tests read ``pyproject.toml``, which is where that is declared.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Each brand's extra, and the distribution of the driver it brings.
DRIVER_EXTRAS = {'mysql': 'mysqlclient', 'postgresql': 'psycopg'}

#: A requirement's distribution name: what comes before any extra, specifier or marker.
_NAME = re.compile(r'[A-Za-z0-9._-]+')


def _project() -> dict[str, object]:
    """Return ``pyproject.toml``'s ``[project]`` table."""
    with (REPO_ROOT / 'pyproject.toml').open('rb') as file:
        project: dict[str, object] = tomllib.load(file)['project']
    return project


def _names(requirements: object) -> set[str]:
    """Return the distribution names of a list of requirements.

    Parameters:
        requirements: The requirements, as ``pyproject.toml`` lists them.

    Returns:
        Each requirement's distribution name, in lower case.
    """
    assert isinstance(requirements, list)
    names = set()
    for requirement in requirements:
        match = _NAME.match(requirement)
        assert match is not None, requirement
        names.add(match.group().lower())
    return names


def _extras() -> dict[str, list[str]]:
    """Return the ``[project.optional-dependencies]`` table."""
    extras = _project()['optional-dependencies']
    assert isinstance(extras, dict)
    return extras


def test_the_base_distribution_has_no_database_driver() -> None:
    """A plain ``rms-opus`` installs neither brand's driver."""
    assert _names(_project()['dependencies']).isdisjoint(DRIVER_EXTRAS.values())


def test_each_brand_has_an_extra_bringing_its_driver() -> None:
    """``mysql`` brings mysqlclient, ``postgresql`` psycopg, and nothing else."""
    extras = _extras()
    for extra, driver in DRIVER_EXTRAS.items():
        assert _names(extras[extra]) == {driver}, extra


def test_an_extra_naming_one_brand_names_both() -> None:
    """The development and benchmark extras carry both drivers, never one alone."""
    brand_extras = {f'rms-opus[{extra}]' for extra in DRIVER_EXTRAS}
    including = {}
    for extra, requirements in _extras().items():
        named = brand_extras.intersection(requirements)
        if named:
            including[extra] = named
    assert set(including) >= {'dev', 'benchmarks'}
    assert all(named == brand_extras for named in including.values()), including
