"""Split a MySQL statement, as the general log wrote it, into tokens."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from benchmarks.pg_dialect._result import REFUSALS


class RefusedError(Exception):
    """Raised when a statement holds a construct no rule translates.

    Attributes:
        reason: The refusal's name, such as ``unknown_function``.
        detail: What in the statement caused it, or None.
    """

    def __init__(self, reason: str, detail: str | None = None) -> None:
        """Name the refusal.

        Parameters:
            reason: The refusal's name, a key of `REFUSALS`.
            detail: What in the statement caused it.
        """
        assert reason in REFUSALS, reason
        super().__init__(reason if detail is None else f'{reason}: {detail}')
        self.reason = reason
        self.detail = detail


class TokenKind(StrEnum):
    """What a lexed token is."""

    SPACE = 'space'
    COMMENT = 'comment'
    HINT = 'hint'
    STRING = 'string'
    IDENTIFIER = 'identifier'
    WORD = 'word'
    NUMBER = 'number'
    VARIABLE = 'variable'
    OPERATOR = 'operator'
    PUNCTUATION = 'punctuation'


@dataclass(frozen=True)
class Token:
    """One lexed token.

    Attributes:
        kind: What it is.
        text: Its text in the statement.
        value: A string literal's value, a backquoted identifier's name, or else the text.
    """

    kind: TokenKind
    text: str
    value: str


#: MySQL's escapes inside a string literal. ``\\%`` and ``\\_`` keep their backslash, so
#: a ``LIKE`` pattern reads them as escaped wildcards; any other escaped character is
#: itself.
_ESCAPES = {
    '0': '\x00', "'": "'", '"': '"', 'b': '\b', 'n': '\n', 'r': '\r', 't': '\t',
    'Z': '\x1a', '\\': '\\', '%': '\\%', '_': '\\_',
}  # fmt: skip
_NUMBER = re.compile(r'0[xX][0-9a-fA-F]+|0[bB][01]+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?')
#: MySQL's operators, longest first so that the longest one at a position is taken.
_OPERATORS = (
    '<=>', '->>', '<=', '>=', '<>', '!=', ':=', '||', '&&', '<<', '>>', '->',
    '=', '<', '>', '+', '-', '*', '/', '%', '!', '~', '^', '&', '|',
)  # fmt: skip
_PUNCTUATION = '(),.;'
#: After these a ``.`` qualifies a name rather than starting a number.
_OPERAND_KINDS = frozenset({TokenKind.WORD, TokenKind.IDENTIFIER, TokenKind.STRING})
#: A ``--`` starts a comment only when a character at or below this follows it.
_LAST_CONTROL_OR_SPACE = 32


def _is_word_char(char: str) -> bool:
    """Say whether a character can be part of an unquoted MySQL identifier or keyword."""
    return char.isalnum() or char in '_$' or ord(char) > 0x7F


def _lex_quoted(text: str, start: int) -> tuple[int, str]:
    """Read a quoted string or identifier starting at ``start``.

    Parameters:
        text: The statement.
        start: The position of the opening quote, a ``'``, ``"`` or backquote.

    Returns:
        The position after the closing quote, and the value with escapes and doubled
        quotes resolved. Inside backquotes only a doubled backquote is special.

    Raises:
        RefusedError: ``lex_error`` when the quote is not closed.
    """
    quote = text[start]
    parts = []
    position = start + 1
    while position < len(text):
        char = text[position]
        if char == '\\' and quote != '`' and position + 1 < len(text):
            parts.append(_ESCAPES.get(text[position + 1], text[position + 1]))
            position += 2
        elif char == quote and text[position + 1 : position + 2] == quote:
            parts.append(quote)
            position += 2
        elif char == quote:
            return position + 1, ''.join(parts)
        else:
            parts.append(char)
            position += 1
    raise RefusedError('lex_error', f'unterminated {quote} quote')


def _starts_number(text: str, position: int, previous: Token | None) -> bool:
    """Say whether a number starts at a position: a digit, or a ``.`` and a digit that
    do not follow a name or a closing parenthesis."""
    if text[position].isdigit():
        return True
    if text[position] != '.' or not text[position + 1 : position + 2].isdigit():
        return False
    return previous is None or (previous.kind not in _OPERAND_KINDS and previous.text != ')')


def _token_end(text: str, position: int, previous: Token | None) -> tuple[int, TokenKind]:
    """Find where the token at a position ends and what it is.

    Quoted strings and identifiers are read by `_lex_quoted`, not here.

    Raises:
        RefusedError: As `tokenize` says.
    """
    char = text[position]
    rest = text[position:]
    if char.isspace():
        end = position + 1
        while end < len(text) and text[end].isspace():
            end += 1
        return end, TokenKind.SPACE
    if char == '#' or (
        rest.startswith('--') and (len(rest) == 2 or ord(rest[2]) <= _LAST_CONTROL_OR_SPACE)
    ):
        end = text.find('\n', position)
        return (len(text) if end < 0 else end), TokenKind.COMMENT
    if rest.startswith('/*'):
        close = text.find('*/', position + 2)
        if close < 0:
            raise RefusedError('lex_error', 'unterminated comment')
        if rest.startswith('/*!'):
            raise RefusedError('executable_comment', text[position : close + 2])
        return close + 2, TokenKind.HINT if rest.startswith('/*+') else TokenKind.COMMENT
    if _starts_number(text, position, previous):
        match = _NUMBER.match(text, position)
        assert match is not None
        if match.group()[:2].lower() in {'0x', '0b'}:
            raise RefusedError('hex_literal', match.group())
        if match.end() < len(text) and _is_word_char(text[match.end()]):
            raise RefusedError('lex_error', f'a name beginning with a digit at {position}')
        return match.end(), TokenKind.NUMBER
    if char == '@':
        end = position + (2 if rest.startswith('@@') else 1)
        if end < len(text) and text[end] in '\'"`':
            end = _lex_quoted(text, end)[0]
        while end < len(text) and (_is_word_char(text[end]) or text[end] == '.'):
            end += 1
        return end, TokenKind.VARIABLE
    if _is_word_char(char):
        end = position + 1
        while end < len(text) and _is_word_char(text[end]):
            end += 1
        if end < len(text) and text[end] in '\'"':
            raise RefusedError('prefixed_string_literal', text[position:end])
        return end, TokenKind.WORD
    if char in _PUNCTUATION:
        return position + 1, TokenKind.PUNCTUATION
    operator = next((op for op in _OPERATORS if rest.startswith(op)), None)
    if operator is None:
        raise RefusedError('lex_error', f'unexpected character {char!r}')
    return position + len(operator), TokenKind.OPERATOR


def tokenize(text: str) -> list[Token]:
    """Split a MySQL statement, as the general log wrote it, into tokens.

    Whitespace and comments are tokens, so the tokens' texts joined are the statement.
    A ``'`` or ``"`` quote opens a string literal (MySQL's default ``sql_mode`` has no
    ``ANSI_QUOTES``), whose value resolves MySQL's backslash escapes and doubled quotes;
    a backquote opens an identifier. ``-- `` starts a comment only when a space or
    control character follows the dashes, as in MySQL. A ``/*+`` comment is a
    `TokenKind.HINT`. A ``.`` followed by a digit starts a number unless it follows a
    name, a string or a closing parenthesis.

    Parameters:
        text: The statement.

    Returns:
        The tokens, in order.

    Raises:
        RefusedError: ``lex_error`` for an unterminated quote or comment, a name that
            begins with a digit, or a character MySQL's lexer would not take here;
            ``executable_comment`` for ``/*!``; ``hex_literal`` for ``0x`` or ``0b``;
            ``prefixed_string_literal`` for ``X'..'``, ``N'..'`` or a character-set
            introducer.
    """
    tokens: list[Token] = []
    position = 0
    previous: Token | None = None
    while position < len(text):
        if text[position] in '\'"`':
            end, value = _lex_quoted(text, position)
            kind = TokenKind.IDENTIFIER if text[position] == '`' else TokenKind.STRING
            token = Token(kind, text[position:end], value)
        else:
            end, kind = _token_end(text, position, previous)
            token = Token(kind, text[position:end], text[position:end])
        tokens.append(token)
        if kind is not TokenKind.SPACE:
            previous = token
        position = end
    return tokens
