"""Resolve each ``ORDER BY`` key to a column and apply the text and NULL-order rules."""

from __future__ import annotations

from benchmarks.pg_dialect._lexer import RefusedError, TokenKind
from benchmarks.pg_dialect._profile import ColumnOrder, ColumnProfile, quote_identifier
from benchmarks.pg_dialect._result import FLAG_ORDER
from benchmarks.pg_dialect._structure import StructureParser
from benchmarks.pg_dialect._view import Item, Key, Level, Source

#: What a key that names no column is taken to be: not text, and possibly NULL.
_NO_COLUMN = ColumnProfile(ColumnOrder.NOT_TEXT, nullable=True)
#: Functions whose value is a count or a position: a number, never NULL.
_NEVER_NULL_NUMBERS = frozenset({'COUNT', 'ROW_NUMBER', 'RANK', 'DENSE_RANK'})


class SortKeyRules(StructureParser):
    """Rewrite the sort keys of every parsed query block."""

    def rewrite_sort_keys(self) -> None:
        """Apply the text-profile and NULL-order rules to every window and block key.

        Raises:
            RefusedError: For a key that does not resolve (`_resolve_key`).
        """
        for level in self.levels:
            for key in level.window_keys:
                self._rewrite_key(level, key, window=True)
            for key in level.keys:
                self._rewrite_key(level, key, window=False)

    def _rewrite_key(self, level: Level, key: Key, *, window: bool) -> None:
        """Rewrite one key.

        A key on a column the profile marks `ColumnOrder.UPPER` sorts by ``upper()``; on
        one marked `ColumnOrder.DIFFERS` or `ColumnOrder.UNMEASURED` it is left, and the
        statement flagged. A key that can be NULL gets ``NULLS FIRST`` ascending and
        ``NULLS LAST`` descending, where MySQL puts NULLs.
        """
        column, replacement = self._resolve_key(level, key, window=window)
        if column.order is ColumnOrder.UPPER:
            if replacement is None:
                self.before[self.sig[key.start]] += 'upper('
                self.after[self.sig[key.end - 1]] += ')'
            else:
                # An ordinal or an output name: one token, replaced by the item's expression.
                self.set_text(key.start, f'upper({replacement})')
            self.rules.add('text_sort_upper')
            if not window and level.distinct is not None:
                self._distinct_as_group_by(level)
        elif column.order is ColumnOrder.DIFFERS:
            self.rules.add('text_sort_differs')
            self.flags.add(FLAG_ORDER)
        elif column.order is ColumnOrder.UNMEASURED:
            self.rules.add('text_sort_unmeasured')
            self.flags.add(FLAG_ORDER)
        if column.nullable:
            last = key.direction if key.direction is not None else key.end - 1
            self.after[self.sig[last]] += ' NULLS LAST' if key.descending else ' NULLS FIRST'
            self.rules.add('nulls_order')

    def _resolve_key(
        self, level: Level, key: Key, *, window: bool
    ) -> tuple[ColumnProfile, str | None]:
        """Resolve a sort key to the profile of the column it sorts by.

        A key of the block's own ``ORDER BY`` can be an ordinal or a select-list name,
        which MySQL resolves before the sources' columns; an ``upper()`` then wraps the
        item's expression, since PostgreSQL does not see output names inside one. A name
        is matched without regard to case, as MySQL matches it, and written as the
        select list spells it, since PostgreSQL matches a quoted output name exactly. An
        ordinal is refused in a block whose select list holds ``*`` or ``x.*``, whose
        items the translator cannot count. Any other key is resolved as an expression
        (`_resolve_expression`).

        Returns:
            The column's profile, and the expression an ``upper()`` wraps when it is not
            the key's own.

        Raises:
            RefusedError: ``sort_key_expression`` for an expression over columns,
                ``sort_key_unresolved``, ``sort_key_ambiguous``,
                ``sort_key_unknown_column`` or ``sort_key_ordinal_star``.
        """
        token = self.token(key.start)
        if not window and key.end - key.start == 1 and token.kind is TokenKind.NUMBER:
            if any(self.token(item.end - 1).text == '*' for item in level.items):
                raise RefusedError('sort_key_ordinal_star', token.text)
            number = int(token.text) if token.text.isdigit() else 0
            if not 1 <= number <= len(level.items):
                raise RefusedError('sort_key_unresolved', token.text)
            item = level.items[number - 1]
            return self._resolve_item(level, item), self.render(item.start, item.end)
        reference = self.column_reference(key.start, key.end)
        if reference is not None and len(reference) == 1 and not window:
            named = [
                i
                for i in level.items
                if i.name is not None and i.name.lower() == reference[0].lower()
            ]
            if len({self.render(i.start, i.end) for i in named}) > 1:
                raise RefusedError('sort_key_ambiguous', reference[0])
            if len(named) > 0:
                item = named[0]
                found = self._resolve_item(level, item)
                assert item.name is not None
                if item.name != reference[0] and found.order is not ColumnOrder.UPPER:
                    # An upper() key is replaced by the item's expression instead.
                    self.set_text(key.start, quote_identifier(item.name))
                    self.rules.add('sort_key_alias_case')
                return found, self.render(item.start, item.end)
        return self._resolve_expression(level, key.start, key.end), None

    def _names_a_column(self, start: int, end: int) -> bool:
        """Say whether any identifier lies between two positions."""
        return any(self.is_identifier(position) for position in range(start, end))

    def _resolve_item(self, level: Level, item: Item) -> ColumnProfile:
        """Resolve a select-list item's expression (`_resolve_expression`)."""
        return self._resolve_expression(level, item.start, item.end)

    def _resolve_expression(self, level: Level, start: int, end: int) -> ColumnProfile:
        """Resolve an expression a key sorts by.

        A column reference takes its column's profile. ``COUNT``, ``ROW_NUMBER``,
        ``RANK`` and ``DENSE_RANK``, as aggregates or windows, are numbers and never
        NULL. ``MIN`` or ``MAX`` of a column that is not text, or whose byte order is
        MySQL's, has its column's order and can be NULL; of any other text column it
        is refused, since PostgreSQL would pick its value by byte order. An expression
        naming no column (a constant, ``COUNT(*)``) is not text.

        Raises:
            RefusedError: ``sort_key_expression`` for any other expression over columns.
        """
        reference = self.column_reference(start, end)
        if reference is not None:
            return self._resolve_column(level, reference)
        function = self._function_profile(level, start, end)
        if function is not None:
            return function
        if not self._names_a_column(start, end):
            return _NO_COLUMN
        raise RefusedError('sort_key_expression', self.render(start, end))

    def _function_profile(self, level: Level, start: int, end: int) -> ColumnProfile | None:
        """Return the profile of a whole-range call `_resolve_expression` knows, or None."""
        if self.roles[self.sig[start]] != 'function' or not self.is_punctuation(start + 1, '('):
            return None
        closing = self.match[start + 1]
        window = self.keyword(closing + 1) == 'OVER' and self.is_punctuation(closing + 2, '(')
        if closing != end - 1 and not (window and self.match[closing + 2] == end - 1):
            return None
        name = self.token(start).value.upper()
        if name in _NEVER_NULL_NUMBERS:
            return ColumnProfile(ColumnOrder.NOT_TEXT, nullable=False)
        reference = self.column_reference(start + 2, closing)
        if name in {'MIN', 'MAX'} and reference is not None:
            found = self._resolve_column(level, reference)
            if found.order in {ColumnOrder.NOT_TEXT, ColumnOrder.BYTES}:
                return ColumnProfile(found.order, nullable=True)
        return None

    def _resolve_column(self, level: Level, reference: list[str]) -> ColumnProfile:
        """Resolve a column reference through aliases and derived tables, then outward.

        A qualified reference names a source by its alias. An unqualified one must be a
        column of exactly one source of its block; failing that, of an enclosing block.

        Raises:
            RefusedError: ``sort_key_unresolved``, ``sort_key_ambiguous`` or
                ``sort_key_unknown_column``.
        """
        column = reference[-1]
        scope: Level | None = level
        while scope is not None:
            if len(reference) == 2:
                source = next((s for s in scope.sources if s.alias == reference[0]), None)
                if source is not None:
                    return self._source_column(source, column)
            else:
                owners = [s for s in scope.sources if self._source_has(s, column)]
                if len(owners) > 1:
                    raise RefusedError('sort_key_ambiguous', column)
                if len(owners) == 1:
                    return self._source_column(owners[0], column)
            scope = scope.parent
        raise RefusedError('sort_key_unresolved', '.'.join(reference))

    def _source_has(self, source: Source, column: str) -> bool:
        """Say whether a source has a column.

        Raises:
            RefusedError: ``sort_key_unknown_column`` for a table the profile lacks.
        """
        if source.level is not None:
            return self._derived_item(source.level, column) is not None
        assert source.table is not None
        if source.table not in self.profile.tables:
            raise RefusedError('sort_key_unknown_column', f'{source.table}.{column}')
        return self.profile.column(source.table, column) is not None

    @staticmethod
    def _derived_item(level: Level, column: str) -> Item | None:
        """Return a derived table's item whose output name is ``column``, or None."""
        return next(
            (i for i in level.items if i.name is not None and i.name.lower() == column.lower()),
            None,
        )

    def _source_column(self, source: Source, column: str) -> ColumnProfile:
        """Return the profile of a source's column, NULL-able if an outer join makes it so.

        Raises:
            RefusedError: ``sort_key_unresolved`` or ``sort_key_unknown_column``.
        """
        if source.level is not None:
            item = self._derived_item(source.level, column)
            if item is None:
                raise RefusedError('sort_key_unresolved', f'{source.alias}.{column}')
            found = self._resolve_item(source.level, item)
        else:
            assert source.table is not None
            listed = self.profile.column(source.table, column)
            if listed is None:
                raise RefusedError('sort_key_unknown_column', f'{source.table}.{column}')
            found = listed
        if source.nullable and not found.nullable:
            return ColumnProfile(found.order, nullable=True)
        return found

    def _distinct_as_group_by(self, level: Level) -> None:
        """Turn ``SELECT DISTINCT`` into ``GROUP BY`` every item, for an ``upper()`` key.

        PostgreSQL requires a ``SELECT DISTINCT``'s sort expressions in its select list;
        grouping by every item instead returns the same rows and allows the key.

        Raises:
            RefusedError: ``distinct_sort_key`` when the block already groups or an item
                is not a plain column.
        """
        if level.regrouped:
            return
        if level.grouped or any(self.column_reference(i.start, i.end) is None for i in level.items):
            raise RefusedError('distinct_sort_key')
        assert level.distinct is not None
        assert level.order_at is not None
        self.set_text(level.distinct, '')
        ordinals = ', '.join(str(n) for n in range(1, len(level.items) + 1))
        self.before[self.sig[level.order_at]] += f'GROUP BY {ordinals} '
        level.regrouped = True
        self.rules.add('distinct_as_group_by')
