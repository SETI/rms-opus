"""The bundle descriptors of the command line, resolved into the bundle ids they name.

A *bundle descriptor* is a bundle id, a bundleset name, a holdings path of either, or one
of the mission and instrument shorthands (`_SHORTHANDS`) that stand for a fixed list of
bundlesets and bundles. The positional arguments of ``opus_import`` select bundles with
descriptors and ``--exclude-bundles`` leaves bundles out with them; both are resolved by
one resolver, so a descriptor names the same bundles on either side.

Each descriptor is resolved through pdsfile as a PDS3 path and then as a PDS4 one, in
whatever case it was typed, and must name a bundle or a bundleset that exists: what
pdsfile answers must be named in the descriptor (`_names_answer`), so a bundle it
answers with its bundleset is refused. A version the holdings lack is answered with the
version pdsfile has. A descriptor that stands for no bundle id, as an archive or checksum
path does, is refused. A bundleset stands for its bundles and a bundle for itself, each
spelled as pdsfile names it, which is how the bundle registry and the observation tables
hold it, so every later comparison with them matches on either database brand.

Every invocation that prepares the holdings validates every descriptor it is given,
``--exclude-bundles`` included, before it opens the database (`validate_descriptors`),
so a mistyped one changes nothing. Only an invocation that acts on bundles applies the
exclusion (`uses_bundles`).
"""

from __future__ import annotations

import re
import sys
import traceback
from typing import TYPE_CHECKING

import pdsfile

if TYPE_CHECKING:
    import argparse
    from collections.abc import Iterable, Iterator

    from opus_import.context import ImportContext

# NHK2LO_1001 has to be imported after NHKELO_1001, so the New Horizons bundles are
# listed by hand, in chronological order. Only the raw (1xxx) bundles are listed: the
# calibrated (2xxx) ones are a download product of the raw ones rather than separate
# bundles.
_NHXXLO_BUNDLES = [
    'NHLALO_1001',
    'NHJULO_1001',
    'NHPCLO_1001',
    'NHPELO_1001',
    'NHKCLO_1001',
    'NHKELO_1001',
    'NHK2LO_1001',
]

_NHXXMV_BUNDLES = [
    'NHLAMV_1001',
    'NHJUMV_1001',
    'NHPCMV_1001',
    'NHPEMV_1001',
    'NHKCMV_1001',
    'NHKEMV_1001',
]

_COISS = ['COISS_1xxx', 'COISS_2xxx']
_COCIRS = ['COCIRS_0xxx', 'COCIRS_1xxx', 'COCIRS_5xxx', 'COCIRS_6xxx']
_VGISS = ['VGISS_5xxx', 'VGISS_6xxx', 'VGISS_7xxx', 'VGISS_8xxx']
_HST = ['HSTIx_xxxx', 'HSTJx_xxxx', 'HSTNx_xxxx', 'HSTOx_xxxx', 'HSTUx_xxxx']
_NH = _NHXXLO_BUNDLES + _NHXXMV_BUNDLES

#: The descriptors each command-line shorthand stands for, keyed by the shorthand in
#: upper case: a shorthand is recognized in any case.
_SHORTHANDS: dict[str, list[str]] = {
    'ALL': [
        *_COISS,
        *_COCIRS,
        'COUVIS_0xxx',
        'COVIMS_0xxx',
        *_VGISS,
        'GO_0xxx',
        *_HST,
        *_NH,
        'EBROCC_xxxx',
        'CORSS_8xxx',
        'COUVIS_8xxx',
        'COVIMS_8xxx',
        'VG_28xx',
        'uranus_occs_earthbased',
        'cassini_uvis_solarocc_beckerjarmak2023',
    ],
    'CASSINI': [
        *_COISS,
        *_COCIRS,
        'COUVIS_0xxx',
        'COVIMS_0xxx',
        'CORSS_8xxx',
        'COUVIS_8xxx',
        'COVIMS_8xxx',
    ],
    'COISS': _COISS,
    'COCIRS': _COCIRS,
    'COUVIS': ['COUVIS_0xxx', 'COUVIS_8xxx'],
    'COVIMS': ['COVIMS_0xxx', 'COVIMS_8xxx'],
    'CORSS': ['CORSS_8xxx'],
    'VOYAGER': [*_VGISS, 'VG_28xx'],
    'VGISS': [*_VGISS, 'VG_2810'],
    'VGPPS': ['VG_2801'],
    'VGUVS': ['VG_2802'],
    'VGRSS': ['VG_2803'],
    'GALILEO': ['GO_0xxx'],
    'GOSSI': ['GO_0xxx'],
    'HST': _HST,
    'HUBBLE': _HST,
    'NH': _NH,
    'NEWHORIZONS': _NH,
    'NHLORRI': _NHXXLO_BUNDLES,
    'NHMVIC': _NHXXMV_BUNDLES,
    'EBROCC': ['EBROCC_xxxx'],
}

#: What pdsfile's ``from_path`` raises for a description its preload cannot answer, as
#: its docstring lists them: a bundle name with no underscore or an unknown bundleset
#: gives ValueError or KeyError, an unknown bundle name UnboundLocalError, and a bundleset
#: with no ranks IndexError.
_UNRESOLVED = (KeyError, ValueError, UnboundLocalError, IndexError)

#: A path component that is only a version, which pdsfile reads as the version of the
#: component before it: the ``v1`` of ``GO_0xxx/v1``. pdsfile reads it so only in lower
#: case; ``GO_0xxx/V1`` is a path inside the bundleset, which exists nowhere.
_VERSION_WORD = re.compile(r'v[0-9]+(\.[0-9]*)?')


def _names_answer(descriptor: str, found: pdsfile.PdsFile) -> bool:
    """Return whether the name pdsfile's answer carries is named in the descriptor.

    pdsfile answers a bundle the holdings lack, or one missing from the category tree
    named, with the bundleset it would belong to, and an archive or checksum path to a
    bundle with the bundleset's directory. Its answer is taken only when the name it
    carries, the bundle name of a bundle or the bundleset name of a bundleset, occurs in
    the descriptor's last path component (the one before it when that is only a version,
    as in ``GO_0xxx/v1``), compared without regard to case. A version the holdings lack
    is not caught: pdsfile answers it with the version it has, under the same name.

    Parameters:
        descriptor: The descriptor as typed.
        found: pdsfile's answer, a bundle or a bundleset.
    """
    components = descriptor.rstrip('/').split('/')
    if len(components) > 1 and _VERSION_WORD.fullmatch(components[-1]):
        components.pop()
    name = found.bundlename if found.is_bundle_dir else found.bundleset
    return name.lower() in components[-1].lower()


def _descriptors(values: Iterable[str]) -> list[str]:
    """Return the descriptors some option values hold, each shorthand replaced by its list.

    Parameters:
        values: The values, each a comma-separated list of descriptors.

    Returns:
        The descriptors in the order given, each shorthand, in any case, replaced by the
        descriptors it stands for.
    """
    return [
        descriptor
        for value in values
        for typed in value.split(',')
        for descriptor in _SHORTHANDS.get(typed.upper(), [typed])
    ]


def _resolve(ctx: ImportContext, descriptor: str) -> pdsfile.PdsFile | None:
    """Return the bundle or bundleset a descriptor names, as a PDS3 path or else a PDS4 one.

    Parameters:
        ctx: The import run's context, for the arguments and the logger.
        descriptor: A bundle id, a bundleset name or a holdings path, in any case.

    Returns:
        The file pdsfile resolves the descriptor to, or None when it resolves to nothing,
        to a bundle or bundleset the descriptor does not name (`_names_answer`), to
        something other than a bundle or bundleset, to one that does not exist, or to one
        that stands for no bundle id (`_bundle_ids_of`), as an archive or checksum
        directory, whose every child has a dot in its name, does; each of those is logged
        as fatal. A descriptor pdsfile cannot resolve is logged with both lookups'
        tracebacks, unless ``--log-suppress-traceback``.
    """
    try:
        found = pdsfile.pds3file.Pds3File.from_path(descriptor)
    except _UNRESOLVED:
        tb_pds3 = traceback.format_exc()
        try:
            found = pdsfile.pds4file.Pds4File.from_path(descriptor)
        except _UNRESOLVED:
            msg = f'Bad bundle descriptor {descriptor}'
            if not ctx.args.log_suppress_traceback:
                msg += ':\n\n'
                msg += ('*' * 80) + '\nPDS3:\n\n'
                msg += tb_pds3
                msg += '\n' + ('*' * 80) + '\nPDS4:\n\n'
                msg += traceback.format_exc()
            ctx.logger.log('fatal', msg)
            return None
    if (found.is_bundle_dir or found.is_bundleset_dir) and not _names_answer(descriptor, found):
        ctx.logger.log(
            'fatal',
            f'Bundle descriptor names nothing in the holdings: {descriptor} '
            f'(pdsfile offers {found.logical_path})',
        )
        return None
    valid = True
    if not found.is_bundle_dir and not found.is_bundleset_dir:
        valid = False
        ctx.logger.log('fatal', f'Bundle descriptor not a bundle or bundleset: {descriptor}')
    if not found.exists:
        valid = False
        ctx.logger.log('fatal', f'Bundle descriptor not found: {descriptor}')
    if valid and not _bundle_ids_of(found):
        valid = False
        ctx.logger.log(
            'fatal',
            f'Bundle descriptor names no bundle: {descriptor} '
            f'(pdsfile offers {found.logical_path})',
        )
    return found if valid else None


def _bundle_ids_of(found: pdsfile.PdsFile) -> list[str]:
    """Return the bundle ids a resolved bundle or bundleset stands for, in import order.

    A bundleset stands for its children as pdsfile lists them, except that a New Horizons
    bundleset's listing is reversed, so that its calibrated (``2xxx``) bundle comes
    before its raw (``1xxx``) one: the raw bundle is imported second so that it is the one
    holding the primary filespec, which is what pdsfile reports for those observations.
    A bundle stands for pdsfile's name for it. A name containing a dot is left out: a
    stray file such as a tar archive can sit in a bundleset's directory.

    Parameters:
        found: The bundle or bundleset.

    Returns:
        The bundle ids, spelled as pdsfile spells them.
    """
    if found.is_bundleset_dir:
        names = list(found.childnames)
        if found.bundleset.startswith('NH'):
            names.reverse()
    else:
        names = [found.bundlename]
    return [name for name in names if '.' not in name]


def _resolve_all(ctx: ImportContext, values: Iterable[str]) -> list[str] | None:
    """Return the bundle ids some option values name, or None when any descriptor is bad.

    Parameters:
        ctx: The import run's context, for the arguments and the logger.
        values: The values, each a comma-separated list of descriptors.

    Returns:
        The bundle ids in order, repeats included, or None after every bad descriptor
        has been logged as fatal.
    """
    found = [_resolve(ctx, descriptor) for descriptor in _descriptors(values)]
    resolved = [one for one in found if one is not None]
    if len(resolved) != len(found):
        return None
    return [bundle_id for one in resolved for bundle_id in _bundle_ids_of(one)]


def uses_bundles(args: argparse.Namespace) -> bool:
    """Return whether an invocation acts on bundles, and so applies ``--exclude-bundles``.

    It does when it names bundles, joins the queue, or imports, which on an append
    resumes the registry's unfinished bundles; any other invocation validates the
    exclusion (`validate_descriptors`) and leaves it unused.

    Parameters:
        args: The parsed arguments, after `opus_import.cli.expand_aggregate_options`.

    Returns:
        True when the invocation names bundles, has ``--join`` or imports.
    """
    return bool(args.bundles or args.join or args.do_import)


def _exclusion_values(ctx: ImportContext) -> list[str]:
    """Return the value of ``--exclude-bundles`` as a list of values, empty without it."""
    exclude = ctx.args.exclude_bundles
    return [] if exclude is None or exclude == '' else [exclude]


def excluded_bundle_ids(ctx: ImportContext) -> set[str]:
    """Return the bundle ids ``--exclude-bundles`` names.

    The option holds descriptors, resolved exactly as the bundles selected are
    (`yield_import_bundle_ids`): a bundleset excludes all of its bundles and a shorthand
    all of the ones it stands for, and every id is spelled as the holdings spell it,
    whatever was typed, so that it matches the bundle registry on either database brand.

    Parameters:
        ctx: The import run's context, for the arguments and the logger.

    Returns:
        The bundle ids; none without the option or with it empty.

    Raises:
        SystemExit: If any descriptor does not name a bundle or bundleset that exists.
            Every bad descriptor is logged first, so one run reports all of them.
    """
    excluded = _resolve_all(ctx, _exclusion_values(ctx))
    if excluded is None:
        sys.exit(-1)
    return set(excluded)


def _resolve_command_line(ctx: ImportContext) -> tuple[list[str], list[str]]:
    """Return the bundle ids the command line selects and excludes, exiting on a bad one.

    Parameters:
        ctx: The import run's context, for the arguments and the logger.

    Returns:
        The selected ids, in order and repeats included, and the excluded ones, which are
        resolved only when the invocation acts on bundles (`uses_bundles`) and are
        otherwise empty.

    Raises:
        SystemExit: After every bad descriptor, selected first, has been logged as fatal.
    """
    return _resolve_or_exit(ctx, applies_exclusion=uses_bundles(ctx.args))


def _resolve_or_exit(ctx: ImportContext, *, applies_exclusion: bool) -> tuple[list[str], list[str]]:
    """Resolve the positional descriptors, and the exclusion when asked, exiting on a bad one.

    Parameters:
        ctx: The import run's context, for the arguments and the logger.
        applies_exclusion: Whether to resolve ``--exclude-bundles`` too.

    Returns:
        The selected ids, in order and repeats included, and the excluded ones, empty
        when `applies_exclusion` is False.

    Raises:
        SystemExit: After every bad descriptor, selected first, has been logged as fatal.
    """
    selected = _resolve_all(ctx, ctx.args.bundles or [])
    excluded = _resolve_all(ctx, _exclusion_values(ctx)) if applies_exclusion else []
    if selected is None or excluded is None:
        sys.exit(-1)
    return selected, excluded


def validate_descriptors(ctx: ImportContext) -> None:
    """End the run if any descriptor of the command line is bad, logging every one.

    `opus_import.cli` calls this in every invocation that prepares the holdings, as soon
    as they are prepared and before it opens the database, so that a bad descriptor
    changes nothing. The positional descriptors and ``--exclude-bundles`` are both
    validated whenever they are given, whether or not the invocation acts on bundles,
    so ``opus_import --scorched-earth --yes --register-bundles ...``, which is how
    ``opus_import_all`` erases, refuses a mistyped one before it erases. They are
    resolved as
    `yield_import_bundle_ids` resolves them, and nothing is logged for good ones.

    Parameters:
        ctx: The import run's context, for the arguments and the logger.

    Raises:
        SystemExit: If any descriptor, selected or excluded, does not name a bundle or
            bundleset that exists.
    """
    _resolve_or_exit(ctx, applies_exclusion=True)


def yield_import_bundle_ids(ctx: ImportContext) -> Iterator[str]:
    """Yield the bundle ids named on the command line, in the order they import.

    The ``bundles`` arguments hold descriptors: bundle ids, bundleset names, holdings
    paths of either, and the shorthands (``ALL``, ``CASSINI``, ``COISS``, ``VOYAGER``,
    ``HST``, and the rest) that stand for a fixed list of bundlesets and bundles, each
    matched without regard to case. Each bundleset is expanded into its bundles, and the
    bundles `excluded_bundle_ids` names are dropped, each logged at info level.

    Every bundle id is yielded as pdsfile names the bundle, whatever case and form the
    descriptor was typed in (``coiss_2002`` and ``volumes/COISS_2xxx/COISS_2002`` both
    yield ``COISS_2002``). That is the spelling the bundle registry and the observation
    tables hold, so every later comparison with them matches on either database brand.
    A bundle named more than once is yielded once, where it is first named.

    A New Horizons bundleset yields its calibrated (``2xxx``) bundle before its raw
    (``1xxx``) one, reversing the order the bundleset lists them in.

    The descriptors of ``--exclude-bundles`` are applied only when the invocation acts
    on bundles (`uses_bundles`), and then whether or not any bundle is named; any other
    invocation has had them validated (`validate_descriptors`) and leaves them unused.

    Parameters:
        ctx: The import run's context, for the arguments and the logger.

    Yields:
        One bundle id per bundle to import.

    Raises:
        SystemExit: If any descriptor resolved, selected or excluded, does not name a
            bundle or bundleset that exists. Every bad descriptor is logged first, so
            one run reports all of them.
    """
    selected, excluded = _resolve_command_line(ctx)
    left_out = set(excluded)
    named: set[str] = set()
    for bundle_id in selected:
        if bundle_id in named:
            continue
        named.add(bundle_id)
        if bundle_id in left_out:
            ctx.logger.log('info', f'Excluding bundle: {bundle_id}')
            continue
        yield bundle_id
