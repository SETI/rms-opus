"""A statement's tokens as the rules see them: roles, edits, query blocks and rendering."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from benchmarks.pg_dialect._lexer import RefusedError, TokenKind

if TYPE_CHECKING:
    from benchmarks.pg_dialect._lexer import Token
    from benchmarks.pg_dialect._profile import TextProfile

#: Characters PostgreSQL's lexer joins into one operator when they are adjacent.
_OPERATOR_CHARS = frozenset('+-*/<>=~!@#%^&|`?')


@dataclass
class Item:
    """One select-list item: its expression's positions and its output name, if any."""

    start: int
    end: int
    name: str | None


@dataclass
class Key:
    """One ``ORDER BY`` key: its expression's positions and its direction keyword's."""

    start: int
    end: int
    direction: int | None
    descending: bool


@dataclass
class Source:
    """A ``FROM`` source under its alias: a base table, or a derived table's block.

    ``nullable`` says an outer join can fill its columns with NULL.
    """

    alias: str
    table: str | None
    level: Level | None
    nullable: bool = False


@dataclass
class Level:
    """One query block: its sources, select list, sort keys and grouping.

    ``start`` and ``end`` are the positions it spans, its ``SELECT`` to its end
    (exclusive); for the scope of an ``UPDATE`` or ``DELETE``, the whole statement.
    """

    parent: Level | None
    start: int = 0
    end: int = 0
    items: list[Item] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    keys: list[Key] = field(default_factory=list)
    window_keys: list[Key] = field(default_factory=list)
    distinct: int | None = None
    grouped: bool = False
    order_at: int | None = None
    regrouped: bool = False


def fuses(left: str, right: str) -> bool:
    """Say whether two characters would lex as one token in PostgreSQL if adjacent.

    Parameters:
        left: The last character of what is rendered so far.
        right: The first character of what comes next.

    Returns:
        True when a space must separate them.
    """
    word = left.isalnum() or left in '_$'
    return (
        (word and (right.isalnum() or right in '_$'))
        or (left in _OPERATOR_CHARS and right in _OPERATOR_CHARS)
        or (left == '"' and right == '"')
    )


class TokenView:
    """A statement's tokens, each with a role and an edit, read by significant position.

    A position indexes `sig`, the tokens that are neither whitespace nor comments. Each
    token renders as ``before + out + after``; a rule edits those, never the tokens.

    Attributes:
        tokens: The statement's tokens.
        profile: The text profile.
        out: Each token's rendering.
        before: Text rendered before each token.
        after: Text rendered after each token.
        roles: Each token's role: ``keyword``, ``function``, ``identifier``,
            ``removed`` or empty.
        rules: The rules applied.
        flags: The flags raised.
        sig: The significant tokens' indices.
        match: Each ``(`` position's ``)`` position.
        levels: Every query block, outermost first.
        level_starts: Each query block by its ``SELECT``'s position.
        write_scope: The table an ``UPDATE`` or ``DELETE`` writes, as the scope its own
            clauses read columns in, or None.
    """

    def __init__(self, tokens: list[Token], profile: TextProfile) -> None:
        """Start with every token rendered as written.

        Parameters:
            tokens: The statement's tokens.
            profile: The text profile.
        """
        self.tokens = tokens
        self.profile = profile
        self.out = [token.text for token in tokens]
        self.before = [''] * len(tokens)
        self.after = [''] * len(tokens)
        self.roles = [''] * len(tokens)
        self.rules: set[str] = set()
        self.flags: set[str] = set()
        self.sig: list[int] = []
        self.match: dict[int, int] = {}
        self.levels: list[Level] = []
        self.level_starts: dict[int, Level] = {}
        self.write_scope: Level | None = None

    def level_at(self, position: int) -> Level | None:
        """Return the innermost query block a position lies in, or None.

        Parameters:
            position: The position.

        Returns:
            The block whose span holds it and starts last; outside every block, the
            write's scope (`write_scope`), which is None for any other statement.
        """
        holding = [level for level in self.levels if level.start <= position < level.end]
        if len(holding) == 0:
            return self.write_scope
        return max(holding, key=lambda level: level.start)

    def token(self, position: int) -> Token:
        """Return the token at a position."""
        return self.tokens[self.sig[position]]

    def keyword(self, position: int) -> str | None:
        """Return the upper-cased keyword at a position, or None for any other token."""
        if 0 <= position < len(self.sig) and self.roles[self.sig[position]] == 'keyword':
            return self.token(position).value.upper()
        return None

    def is_punctuation(self, position: int, text: str) -> bool:
        """Say whether the token at a position is the punctuation ``text``."""
        if not 0 <= position < len(self.sig):
            return False
        token = self.token(position)
        return token.kind is TokenKind.PUNCTUATION and token.text == text

    def is_identifier(self, position: int) -> bool:
        """Say whether the token at a position is an identifier."""
        return 0 <= position < len(self.sig) and self.roles[self.sig[position]] == 'identifier'

    def set_text(self, position: int, text: str) -> None:
        """Replace the rendering of the token at a position."""
        self.out[self.sig[position]] = text

    def match_parentheses(self) -> None:
        """Pair every ``(`` position with its ``)`` in `match`.

        Raises:
            RefusedError: ``lex_error`` when they do not balance.
        """
        self.match = {}
        stack = []
        for position in range(len(self.sig)):
            if self.is_punctuation(position, '('):
                stack.append(position)
            elif self.is_punctuation(position, ')'):
                if len(stack) == 0:
                    raise RefusedError('lex_error', 'unbalanced parentheses')
                self.match[stack.pop()] = position
        if len(stack) > 0:
            raise RefusedError('lex_error', 'unbalanced parentheses')

    def render(self, start: int, end: int) -> str:
        """Render positions ``start`` to ``end`` (exclusive) with every edit applied.

        The whitespace and comments between them are kept, a run of whitespace left by a
        removed token is rendered once, and a space is put wherever two renderings would
        otherwise lex as one token.
        """
        pieces: list[str] = []
        for index in range(self.sig[start], self.sig[end - 1] + 1):
            piece = self.before[index] + self.out[index] + self.after[index]
            if piece == '' or (piece.isspace() and len(pieces) > 0 and pieces[-1][-1].isspace()):
                continue
            if len(pieces) > 0 and fuses(pieces[-1][-1], piece[0]):
                pieces.append(' ')
            pieces.append(piece)
        return ''.join(pieces).strip()

    def check_schema(self, name: str) -> None:
        """Refuse a schema other than the one the profile describes.

        Raises:
            RefusedError: ``foreign_schema``.
        """
        if name != self.profile.schema:
            raise RefusedError('foreign_schema', name)

    def column_reference(self, start: int, end: int) -> list[str] | None:
        """Read a column reference spanning two positions.

        Returns:
            ``[table, column]`` or ``[column]``, or None when the positions hold anything
            else. A ``schema.table.column`` reference must name the profile's schema.

        Raises:
            RefusedError: ``foreign_schema``.
        """
        names = []
        for offset, position in enumerate(range(start, end)):
            if offset % 2 == 0 and self.is_identifier(position):
                names.append(self.token(position).value)
            elif not (offset % 2 == 1 and self.is_punctuation(position, '.')):
                return None
        if len(names) == 0 or (end - start) % 2 == 0 or len(names) > 3:
            return None
        if len(names) == 3:
            self.check_schema(names[0])
            names = names[1:]
        return names

    def split(self, start: int, end: int) -> list[tuple[int, int]]:
        """Split positions ``start`` to ``end`` at the commas outside parentheses.

        Raises:
            RefusedError: ``unsupported_statement`` for an empty part.
        """
        parts = []
        first = start
        position = start
        while position < end:
            if position in self.match:
                position = self.match[position] + 1
                continue
            if self.is_punctuation(position, ','):
                parts.append((first, position))
                first = position + 1
            position += 1
        parts.append((first, end))
        if any(a >= b for a, b in parts):
            raise RefusedError('unsupported_statement', 'an empty list item')
        return parts
