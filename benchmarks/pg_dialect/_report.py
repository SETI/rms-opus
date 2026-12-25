"""Count how a capture's statements were translated, and the command that prints it."""

from __future__ import annotations

import argparse
import collections
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from benchmarks import query_capture
from benchmarks.pg_dialect._profile import TextProfile
from benchmarks.pg_dialect._result import Outcome
from benchmarks.pg_dialect._translate import translate

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from benchmarks.pg_dialect._result import Translation


@dataclass
class Counts:
    """How a capture's statements were translated.

    Attributes:
        classes: Statements per ``(class, outcome)``.
        rules: Statements per rule they used.
        flags: Statements per flag.
        refusals: Statements per refusal reason.
        refusal_details: Statements per ``(reason, detail)``.
    """

    classes: collections.Counter[tuple[str, str]] = field(default_factory=collections.Counter)
    rules: collections.Counter[str] = field(default_factory=collections.Counter)
    flags: collections.Counter[str] = field(default_factory=collections.Counter)
    refusals: collections.Counter[str] = field(default_factory=collections.Counter)
    refusal_details: collections.Counter[tuple[str, str]] = field(
        default_factory=collections.Counter
    )


def count(translations: Iterable[Translation]) -> Counts:
    """Count translations per class and outcome, rule, flag and refusal.

    Parameters:
        translations: The translations.

    Returns:
        The counts.
    """
    counts = Counts()
    for translation in translations:
        counts.classes[(translation.statement_class.value, translation.outcome.value)] += 1
        counts.rules.update(translation.rules)
        counts.flags.update(translation.flags)
        if translation.outcome is Outcome.REFUSED:
            reason = '' if translation.reason is None else translation.reason
            detail = '' if translation.detail is None else translation.detail
            counts.refusals[reason] += 1
            counts.refusal_details[(reason, detail)] += 1
    return counts


def format_counts(title: str, counts: Counts) -> str:
    """Render counts as plain text: the total, then one section per kind of count.

    Parameters:
        title: The heading, such as the capture's path.
        counts: The counts.

    Returns:
        The text, one count per line, its number first.
    """
    lines = [title, f'  statements: {sum(counts.classes.values())}', '  class / outcome:']
    lines += [f'    {n:6d}  {c} / {o}' for (c, o), n in sorted(counts.classes.items())]
    lines.append('  rules:')
    lines += [f'    {n:6d}  {r}' for r, n in sorted(counts.rules.items())]
    lines.append('  flags:')
    lines += [f'    {n:6d}  {f}' for f, n in sorted(counts.flags.items())]
    lines.append('  refusals:')
    for reason, number in sorted(counts.refusals.items()):
        lines.append(f'    {number:6d}  {reason}')
        lines += [
            f'    {n:6d}    {d}'
            for (r, d), n in sorted(counts.refusal_details.items())
            if r == reason and d != ''
        ]
    return '\n'.join(lines)


def _describe(tag: str, position: int, translation: Translation) -> str:
    """Render one translation for ``--show``: a comment line, then the statement."""
    head = ' '.join(
        part
        for part in (
            f'-- {tag} #{position}',
            translation.statement_class.value,
            translation.outcome.value,
            '' if translation.reason is None else translation.reason,
            '' if translation.detail is None else translation.detail,
            ','.join(translation.rules),
        )
        if part != ''
    )
    return f'{head}\n{translation.mysql if translation.sql is None else translation.sql}'


def main(argv: Sequence[str] | None = None) -> int:
    """Translate captures and print their counts, and on request their statements.

    Parameters:
        argv: The command line's arguments, without the program name.

    Returns:
        The exit status, 0: a refusal is a finding, not a failure.
    """
    parser = argparse.ArgumentParser(
        prog='python -m benchmarks.pg_dialect',
        description='Translate captured MySQL statements for PostgreSQL and count how.',
    )
    parser.add_argument('captures', type=Path, nargs='+', help='capture files')
    parser.add_argument('--profile', type=Path, required=True, help='the text profile (JSON)')
    parser.add_argument(
        '--show',
        choices=('refused', 'all'),
        help='also print each refused statement, or every statement, before the counts',
    )
    args = parser.parse_args(argv)
    profile = TextProfile.load(args.profile)
    for path in args.captures:
        translations = []
        for block in query_capture.read_capture(path):
            for position, statement in enumerate(block.statements):
                translation = translate(statement.text, profile)
                translations.append(translation)
                if args.show == 'all' or (
                    args.show == 'refused' and translation.outcome is Outcome.REFUSED
                ):
                    print(_describe(block.tag, position, translation))
        print(format_counts(str(path), count(translations)))
    return 0
