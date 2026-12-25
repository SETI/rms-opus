"""A view's ``SELECT``, as MySQL prints it, read into tokens for the copy's layout."""

from __future__ import annotations

import pytest

from benchmarks.brand_copy._definition import CopyError, View
from benchmarks.brand_copy._pg_layout import ViewTokenKind, described_view, view_tokens

_SPACE = ViewTokenKind.SPACE
_IDENTIFIER = ViewTokenKind.IDENTIFIER
_WORD = ViewTokenKind.WORD
_OTHER = ViewTokenKind.OTHER


@pytest.mark.parametrize(
    'select',
    [
        'select `s`.`t`.`a``b` AS `a``b`,`c` AS `c` from `s`.`t`',
        "select 'a' AS `x` from `t` where `t`.`a` = 1 -- note",
        'select `t`.`a` AS `a` from `t',
        'SELECT\t`é`\nAS `é` FROM `t`',
    ],
    ids=['plain', 'other-forms', 'unclosed', 'other-space-and-letters'],
)
def test_the_tokens_joined_are_the_select(select: str) -> None:
    """Every character is in a token."""
    assert ''.join(token.text for token in view_tokens(select)) == select


def test_a_backquoted_identifier_is_its_name() -> None:
    """Doubled backquotes are one; a word and the punctuation around it stay as written."""
    tokens = view_tokens('select `t`.`a``b`,x$1')
    assert [(token.kind, token.value) for token in tokens] == [
        (_WORD, 'select'),
        (_SPACE, ' '),
        (_IDENTIFIER, 't'),
        (_OTHER, '.'),
        (_IDENTIFIER, 'a`b'),
        (_OTHER, ','),
        (_WORD, 'x$1'),
    ]


def test_a_quote_or_an_unclosed_backquote_is_one_character() -> None:
    """Neither opens anything: a string is not a name, and a name must be closed."""
    assert [(token.kind, token.text) for token in view_tokens("'a' `b")] == [
        (_OTHER, "'"),
        (_WORD, 'a'),
        (_OTHER, "'"),
        (_SPACE, ' '),
        (_OTHER, '`'),
        (_WORD, 'b'),
    ]


def test_a_view_whose_table_is_not_closed_is_refused() -> None:
    """An unclosed backquote is no name."""
    with pytest.raises(CopyError, match=r'view v: .*\(a name expected\)'):
        described_view(View('v', (), 'select `t`.`a` AS `a` from `t', True, '', ()), 's')
