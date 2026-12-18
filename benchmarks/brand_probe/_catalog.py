"""What the probe does with each captured statement, and the MySQL session it runs in."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from benchmarks import query_capture
from benchmarks.pg_dialect import Outcome, StatementClass, TokenKind, tokenize, translate

if TYPE_CHECKING:
    from collections.abc import Sequence

    from benchmarks.pg_dialect import TextProfile, Token, Translation


class ProbeKind(StrEnum):
    """What the probe does with a captured statement."""

    #: A read, executed and fetched.
    READ = 'read'
    #: A read that locks rows (``FOR UPDATE``, ``FOR SHARE``), executed and fetched in a
    #: transaction that is rolled back.
    LOCKING_READ = 'locking_read'
    #: A write that reads (``INSERT ... SELECT``): its ``SELECT`` executed and fetched,
    #: and the write itself executed into a scratch table.
    BUILD = 'build'
    #: A plain write, counted and not executed.
    WRITE = 'write'
    #: A statement the translator does not replay (session state, transaction control,
    #: DDL, ``SHOW``, the general log's ``None``), counted by its reason.
    NOT_REPLAYED = 'not_replayed'
    #: A statement the translator refused, listed with its reason; executed on neither
    #: server.
    REFUSED = 'refused'


#: The kinds whose statements are executed.
EXECUTED_KINDS = frozenset({ProbeKind.READ, ProbeKind.LOCKING_READ, ProbeKind.BUILD})

#: The words after ``FOR`` that make a read lock rows.
_LOCKING_WORDS = frozenset({'UPDATE', 'SHARE'})

#: The words after ``SET`` that only say a setting's scope.
_SESSION_SCOPE = frozenset({'SESSION', 'LOCAL'})

#: The words after ``SET`` that would change the server rather than the session.
_SERVER_SCOPE = frozenset({'GLOBAL', 'PERSIST', 'PERSIST_ONLY'})


@dataclass(frozen=True)
class Clauses:
    """The clauses at a statement's top level that decide how its rows compare.

    Attributes:
        order_by: Whether it has ``ORDER BY`` outside any parentheses.
        limit: Whether it has ``LIMIT`` outside any parentheses.
        locking: Whether it has ``FOR UPDATE`` or ``FOR SHARE`` outside any parentheses.
    """

    order_by: bool
    limit: bool
    locking: bool


def _significant(tokens: Sequence[Token]) -> list[Token]:
    """Return the tokens that are neither space nor comments nor hints."""
    ignored = {TokenKind.SPACE, TokenKind.COMMENT, TokenKind.HINT}
    return [token for token in tokens if token.kind not in ignored]


def top_level_clauses(text: str) -> Clauses:
    """Find the top-level clauses of a MySQL statement.

    Parameters:
        text: The statement; it must lex (`benchmarks.pg_dialect.tokenize`).

    Returns:
        Which of ``ORDER BY``, ``LIMIT`` and a locking ``FOR`` appear outside every
        parenthesis, so an ``ORDER BY`` inside ``OVER (...)`` or a subquery is not one.
    """
    tokens = _significant(tokenize(text))
    depth = 0
    order_by = limit = locking = False
    for index, token in enumerate(tokens):
        if token.kind is TokenKind.PUNCTUATION and token.text == '(':
            depth += 1
        elif token.kind is TokenKind.PUNCTUATION and token.text == ')':
            depth -= 1
        elif depth == 0 and token.kind is TokenKind.WORD:
            word = token.text.upper()
            following = tokens[index + 1].text.upper() if index + 1 < len(tokens) else ''
            order_by = order_by or (word == 'ORDER' and following == 'BY')
            limit = limit or word == 'LIMIT'
            locking = locking or (word == 'FOR' and following in _LOCKING_WORDS)
    return Clauses(order_by=order_by, limit=limit, locking=locking)


@dataclass(frozen=True)
class ProbeStatement:
    """One captured statement and what the probe does with it.

    Attributes:
        tag: Its block's tag.
        position: Its place in the block, from 0.
        kind: What the probe does with it.
        translation: What the translator made of it.
        mysql_select: The MySQL text whose rows are fetched: the statement for a read,
            the ``SELECT`` of a build; None for a statement not executed.
        clauses: The top-level clauses of `mysql_select`, or all False when there is
            none.
    """

    tag: str
    position: int
    kind: ProbeKind
    translation: Translation
    mysql_select: str | None
    clauses: Clauses

    @property
    def key(self) -> str:
        """The statement's name in a result: ``<tag>#<position>``."""
        return statement_key(self.tag, self.position)

    def catalog_entry(self) -> dict[str, Any]:
        """Describe the statement for a result file.

        Returns:
            Its tag, position, kind, the translator's class, outcome, reason, detail,
            rules and flags, the statement timeout it carried, and its top-level clauses.
        """
        translation = self.translation
        return {
            'tag': self.tag,
            'position': self.position,
            'kind': self.kind.value,
            'class': translation.statement_class.value,
            'outcome': translation.outcome.value,
            'reason': translation.reason,
            'detail': translation.detail,
            'rules': list(translation.rules),
            'flags': list(translation.flags),
            'timeout_ms': translation.statement_timeout_ms,
            'order_by': self.clauses.order_by,
            'limit': self.clauses.limit,
        }


@dataclass(frozen=True)
class ProbeBlock:
    """One captured block: the statements one scenario request issued.

    Attributes:
        tag: ``<scenario>/<request>``.
        url: The request's URL.
        statements: Its statements, in capture order.
    """

    tag: str
    url: str
    statements: tuple[ProbeStatement, ...]

    @property
    def executed(self) -> tuple[ProbeStatement, ...]:
        """The statements the probe executes, in order."""
        return tuple(statement for statement in self.statements if statement.kind in EXECUTED_KINDS)

    @property
    def family(self) -> str:
        """The scenario family: the tag up to its first ``.`` or ``/``."""
        return self.tag.split('/')[0].split('.')[0]


def statement_key(tag: str, position: int) -> str:
    """Name a statement in a result.

    Parameters:
        tag: Its block's tag.
        position: Its place in the block.

    Returns:
        ``<tag>#<position>``.
    """
    return f'{tag}#{position}'


_NO_CLAUSES = Clauses(order_by=False, limit=False, locking=False)


def probe_statement(tag: str, position: int, translation: Translation) -> ProbeStatement:
    """Decide what the probe does with one translated statement.

    Parameters:
        tag: Its block's tag.
        position: Its place in the block.
        translation: What the translator made of it.

    Returns:
        The statement: a refusal is `ProbeKind.REFUSED` and a statement not replayed
        `ProbeKind.NOT_REPLAYED`, whatever their class; a translated read is a
        `ProbeKind.LOCKING_READ` when its top level locks rows and a `ProbeKind.READ`
        otherwise; a translated write that reads is a `ProbeKind.BUILD`; any other
        translated write a `ProbeKind.WRITE`.
    """
    if translation.outcome is Outcome.REFUSED:
        return ProbeStatement(tag, position, ProbeKind.REFUSED, translation, None, _NO_CLAUSES)
    if translation.outcome is Outcome.NOT_REPLAYED:
        kind = ProbeKind.NOT_REPLAYED
        return ProbeStatement(tag, position, kind, translation, None, _NO_CLAUSES)
    if translation.statement_class is StatementClass.READ:
        clauses = top_level_clauses(translation.mysql)
        kind = ProbeKind.LOCKING_READ if clauses.locking else ProbeKind.READ
        return ProbeStatement(tag, position, kind, translation, translation.mysql, clauses)
    if translation.statement_class is StatementClass.WRITE_SELECT:
        select = query_capture.inner_select(translation.mysql)
        clauses = top_level_clauses(select)
        return ProbeStatement(tag, position, ProbeKind.BUILD, translation, select, clauses)
    return ProbeStatement(tag, position, ProbeKind.WRITE, translation, None, _NO_CLAUSES)


def probe_blocks(blocks: Sequence[query_capture.Block], profile: TextProfile) -> list[ProbeBlock]:
    """Translate a capture and decide what the probe does with every statement.

    Parameters:
        blocks: The capture's blocks (`benchmarks.query_capture.read_capture`).
        profile: The text profile the translation uses.

    Returns:
        One `ProbeBlock` per captured block, in capture order.
    """
    return [
        ProbeBlock(
            tag=block.tag,
            url=block.url,
            statements=tuple(
                probe_statement(block.tag, position, translate(statement.text, profile))
                for position, statement in enumerate(block.statements)
            ),
        )
        for block in blocks
    ]


def select_blocks(blocks: Sequence[ProbeBlock], tags: Sequence[str]) -> list[ProbeBlock]:
    """Keep the named blocks, in capture order.

    Parameters:
        blocks: Every block.
        tags: The tags to keep; every block when empty.

    Returns:
        The blocks kept.

    Raises:
        ValueError: If a tag names no block.
    """
    if len(tags) == 0:
        return list(blocks)
    known = {block.tag for block in blocks}
    unknown = sorted(set(tags) - known)
    if len(unknown) > 0:
        raise ValueError(f'the capture has no block {", ".join(unknown)}')
    wanted = set(tags)
    return [block for block in blocks if block.tag in wanted]


def setting_name(text: str) -> str | None:
    """Name the session setting a MySQL ``SET`` statement changes.

    Parameters:
        text: A statement.

    Returns:
        None when it is not a ``SET``; otherwise the setting's lower-case name, with
        ``SET NAMES`` and ``SET CHARACTER SET`` named ``names`` and ``SET TRANSACTION``
        named ``transaction``.

    Raises:
        ValueError: If it changes the server rather than the session, or several
            settings at once.
    """
    tokens = _significant(tokenize(text))
    if len(tokens) == 0 or tokens[0].text.upper() != 'SET':
        return None
    words = tokens[1:]
    if len(words) > 0 and words[0].text.upper() in _SERVER_SCOPE:
        raise ValueError(f'{text!r} changes the server, not the session')
    if len(words) > 0 and words[0].text.upper() in _SESSION_SCOPE:
        words = words[1:]
    if any(token.kind is TokenKind.PUNCTUATION and token.text == ',' for token in words):
        raise ValueError(f'{text!r} changes several settings at once')
    if len(words) == 0:
        raise ValueError(f'{text!r} names no setting')
    first = words[0]
    if first.kind is TokenKind.VARIABLE:
        scope, _, name = first.text.lstrip('@').rpartition('.')
        if scope.upper() in _SERVER_SCOPE:
            raise ValueError(f'{text!r} changes the server, not the session')
        return name.lower()
    word = first.text.upper()
    if word in {'NAMES', 'CHARACTER', 'CHARSET'}:
        return 'names'
    return word.lower()


def mysql_session_setup(blocks: Sequence[query_capture.Block]) -> tuple[str, ...]:
    """Return the statements that put a MySQL connection in the capture's session state.

    The capture's ``SET`` statements change settings for the request that issued them
    and set some back afterwards (``autocommit``, the lock wait timeout around a search
    build). The state they leave a connection in is, for each setting they change, the
    last statement that sets it.

    Parameters:
        blocks: The capture's blocks.

    Returns:
        For each setting, the last ``SET`` statement of the capture that changes it, in
        the order the settings first appear.

    Raises:
        ValueError: As `setting_name` raises.
    """
    last: dict[str, str] = {}
    for block in blocks:
        for statement in block.statements:
            if query_capture.classify(statement.text) != 'execute':
                continue
            name = setting_name(statement.text)
            if name is not None:
                last[name] = statement.text
    return tuple(last.values())
