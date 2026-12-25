"""Rules that depend on the class of a column an operator reads: ``LIKE`` and enum order."""

from __future__ import annotations

from typing import TYPE_CHECKING

from benchmarks.pg_dialect._lexer import RefusedError, TokenKind
from benchmarks.pg_dialect._profile import ColumnOrder, ColumnProfile
from benchmarks.pg_dialect._sort_keys import SortKeyRules

if TYPE_CHECKING:
    from benchmarks.pg_dialect._lexer import Token
    from benchmarks.pg_dialect._profile import TextProfile

#: The operators that compare by order, which MySQL applies to an enum's string.
_ORDER_OPERATORS = frozenset({'<', '<=', '>', '>='})
#: The aggregates that pick a value by order, which MySQL applies to an enum's string.
_ORDER_AGGREGATES = frozenset({'MIN', 'MAX'})
#: The quantifiers whose parenthesized subquery is a comparison's operand.
_QUANTIFIERS = frozenset({'ANY', 'SOME', 'ALL'})
#: The operators that compare for equality, which MySQL applies to an enum's member
#: index when the other side is a number.
_EQUALITY_OPERATORS = frozenset({'=', '<>', '!='})


class ColumnRules(SortKeyRules):
    """Rewrite each ``LIKE`` by its column's class, and refuse enum order comparisons.

    Attributes:
        likes: The token index of each ``LIKE`` keyword, recorded as it is classified.
    """

    def __init__(self, tokens: list[Token], profile: TextProfile) -> None:
        """Start with no ``LIKE`` recorded.

        Parameters:
            tokens: The statement's tokens.
            profile: The text profile.
        """
        super().__init__(tokens, profile)
        self.likes: list[int] = []

    def rewrite_likes(self) -> None:
        """Write each ``LIKE`` as its left operand's class asks.

        A ``LIKE`` whose left operand is a column the profile marks `ColumnOrder.UPPER`
        becomes ``upper(column) LIKE upper(pattern)``, with ``upper()`` of the
        ``ESCAPE`` character too when one is given: ``upper()`` under ``COLLATE "C"``
        changes only ASCII letters, so a ``%``, a ``_`` or a backslash escape keeps its
        meaning, and the copy's ``upper()`` index on the column can serve a prefix
        pattern. Any other ``LIKE`` becomes ``ILIKE``. ``NOT LIKE`` alike.

        Raises:
            RefusedError: ``like_escape_letter`` for an ``upper()`` ``LIKE`` whose
                ``ESCAPE`` character is a letter, which ``upper()`` could turn into
                another of the pattern's letters.
        """
        position_of = {index: position for position, index in enumerate(self.sig)}
        for index in self.likes:
            position = position_of[index]
            left_end = position - 1 if self.keyword(position - 1) == 'NOT' else position
            column = self._reference_before(left_end)
            found = None if column is None else self._column_profile(*column)
            if found is None or found.order is not ColumnOrder.UPPER:
                self.set_text(position, 'ILIKE')
                self.rules.add('like_to_ilike')
                continue
            assert column is not None
            self.set_text(position, 'LIKE')
            self._wrap_upper(*column)
            pattern = self._primary_after(position + 1)
            self._wrap_upper(*pattern)
            if self.keyword(pattern[1]) == 'ESCAPE':
                escape = self._primary_after(pattern[1] + 1)
                if any(self.token(p).value.isalpha() for p in range(*escape)):
                    raise RefusedError('like_escape_letter', self.render(*escape))
                self._wrap_upper(*escape)
            self.rules.add('like_upper')

    def refuse_enum_order(self) -> None:
        """Refuse a statement that compares or aggregates an enum by its order or index.

        Every column read by an operand of ``<``, ``<=``, ``>``, ``>=`` or ``BETWEEN``
        (the operand being the column, call, parenthesized expression, ``CASE ... END``
        expression, subquery, or ``ANY``, ``SOME`` or ``ALL`` subquery beside the
        operator), inside ``MIN()`` or ``MAX()``, or by an operand of ``=``, ``<>`` or
        ``!=`` whose other operand is a number, is resolved; one the
        profile marks `ColumnOrder.ENUM` refuses the statement, as does one naming an
        expression of a derived table, whose enum provenance is not followed. Any other
        column that does not resolve is left to the other rules.

        Raises:
            RefusedError: ``enum_order_comparison``, ``enum_min_max`` or
                ``enum_number_comparison``, naming the column; ``enum_order_unresolved``,
                naming the derived column.
        """
        for position in range(len(self.sig)):
            token = self.token(position)
            if token.kind is TokenKind.OPERATOR and token.text in _ORDER_OPERATORS:
                spans = [self._primary_before(position), self._primary_after(position + 1)]
                self._refuse_enum_in(spans, 'enum_order_comparison')
            elif token.kind is TokenKind.OPERATOR and token.text in _EQUALITY_OPERATORS:
                spans = []
                if self._is_number(position - 1):
                    spans.append(self._primary_after(position + 1))
                after = position + 1
                if after < len(self.sig) and self.token(after).text in {'-', '+'}:
                    after += 1
                if self._is_number(after):
                    spans.append(self._primary_before(position))
                self._refuse_enum_in(spans, 'enum_number_comparison')
            elif self.keyword(position) == 'BETWEEN':
                left_end = position - 1 if self.keyword(position - 1) == 'NOT' else position
                low = self._primary_after(position + 1)
                spans = [self._primary_before(left_end), low]
                if self.keyword(low[1]) == 'AND':
                    spans.append(self._primary_after(low[1] + 1))
                self._refuse_enum_in(spans, 'enum_order_comparison')
            elif (
                self.roles[self.sig[position]] == 'function'
                and token.value.upper() in _ORDER_AGGREGATES
                and self.is_punctuation(position + 1, '(')
            ):
                closing = self.match[position + 1]
                self._refuse_enum_in([(position + 2, closing)], 'enum_min_max')

    def _refuse_enum_in(self, spans: list[tuple[int, int]], reason: str) -> None:
        """Refuse for ``reason`` if any column within the spans gives them a value.

        Within a subquery only its select list gives a value; its other clauses are
        not read.
        """
        for start, end in spans:
            position = start
            while position < end:
                if self.is_punctuation(position, '(') and self.keyword(position + 1) == 'SELECT':
                    subquery = self.level_starts[position + 1]
                    self._refuse_enum_in([(i.start, i.end) for i in subquery.items], reason)
                    position = self.match[position] + 1
                    continue
                if not self.is_identifier(position):
                    position += 1
                    continue
                last = position
                while last + 2 < end and self.is_punctuation(last + 1, '.'):
                    last += 2
                names = [self.token(p).value for p in range(position, last + 1, 2)]
                found = self._column_profile(
                    position, last + 1, expression_refusal='enum_order_unresolved'
                )
                if found is not None and found.order is ColumnOrder.ENUM:
                    raise RefusedError(reason, '.'.join(names))
                position = last + 1

    def _column_profile(
        self, start: int, end: int, *, expression_refusal: str | None = None
    ) -> ColumnProfile | None:
        """Return the profile of the column a reference between two positions names.

        Parameters:
            start: The reference's first position.
            end: The position after it.
            expression_refusal: The refusal to raise when the reference names an
                expression of a derived table, or None to return None for it.

        Returns:
            The profile, or None when the positions hold no column reference or it does
            not resolve in the block it lies in. Such a reference is left to the other
            rules; MySQL itself rejects one that names nothing.

        Raises:
            RefusedError: ``expression_refusal``, naming the reference, when given.
        """
        reference = self.column_reference(start, end)
        level = self.level_at(start)
        if reference is None or level is None:
            return None
        try:
            return self._resolve_column(level, reference)
        except RefusedError as error:
            if expression_refusal is not None and error.reason == 'sort_key_expression':
                raise RefusedError(expression_refusal, '.'.join(reference)) from error
            return None

    def _wrap_upper(self, start: int, end: int) -> None:
        """Render positions ``start`` to ``end`` (exclusive) inside ``upper()``."""
        self.before[self.sig[start]] = 'upper(' + self.before[self.sig[start]]
        self.after[self.sig[end - 1]] += ')'

    def _reference_before(self, position: int) -> tuple[int, int] | None:
        """Return the span of the column reference that ends just before a position."""
        start = position - 1
        if not self.is_identifier(start):
            return None
        while self.is_punctuation(start - 1, '.') and self.is_identifier(start - 2):
            start -= 2
        return start, position

    def _primary_before(self, position: int) -> tuple[int, int]:
        """Return the span of the operand that ends just before a position.

        It is a parenthesized group (with the function it calls, if any), a ``CASE ...
        END`` expression, a column reference, or one token.
        """
        last = position - 1
        if self.is_punctuation(last, ')'):
            opening = next(o for o, c in self.match.items() if c == last)
            if opening > 0 and self.roles[self.sig[opening - 1]] == 'function':
                opening -= 1
            return opening, position
        if self.keyword(last) == 'END':
            return self._case_start(last), position
        reference = self._reference_before(position)
        return (last, position) if reference is None else reference

    def _primary_after(self, position: int) -> tuple[int, int]:
        """Return the span of the operand that starts at a position.

        It is a parenthesized group, a function call, a ``CASE ... END`` expression, an
        ``ANY``, ``SOME`` or ``ALL`` with its parenthesized subquery, a column reference,
        or one token.
        """
        if self.is_punctuation(position, '('):
            return position, self.match[position] + 1
        if self.keyword(position) == 'CASE':
            return position, self._case_end(position) + 1
        if self.keyword(position) in _QUANTIFIERS and self.is_punctuation(position + 1, '('):
            return position, self.match[position + 1] + 1
        if (
            position < len(self.sig)
            and self.roles[self.sig[position]] == 'function'
            and self.is_punctuation(position + 1, '(')
        ):
            return position, self.match[position + 1] + 1
        end = position + 1
        if self.is_identifier(position):
            while self.is_punctuation(end, '.') and self.is_identifier(end + 1):
                end += 2
        return position, end

    def _is_number(self, position: int) -> bool:
        """Say whether the token at a position is a number."""
        return 0 <= position < len(self.sig) and self.token(position).kind is TokenKind.NUMBER

    def _case_start(self, end: int) -> int:
        """Return the position of the ``CASE`` that the ``END`` at a position closes."""
        depth = 0
        for position in range(end, -1, -1):
            word = self.keyword(position)
            if word == 'END':
                depth += 1
            elif word == 'CASE':
                depth -= 1
                if depth == 0:
                    return position
        raise RefusedError('unsupported_statement', 'END')

    def _case_end(self, start: int) -> int:
        """Return the position of the ``END`` that closes the ``CASE`` at a position."""
        depth = 0
        for position in range(start, len(self.sig)):
            word = self.keyword(position)
            if word == 'CASE':
                depth += 1
            elif word == 'END':
                depth -= 1
                if depth == 0:
                    return position
        raise RefusedError('unsupported_statement', 'CASE')
