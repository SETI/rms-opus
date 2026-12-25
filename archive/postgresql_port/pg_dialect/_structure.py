"""Find a statement's query blocks: their select lists, sources, joins and sort keys."""

from __future__ import annotations

from benchmarks.pg_dialect._lexer import RefusedError, TokenKind
from benchmarks.pg_dialect._result import StatementClass
from benchmarks.pg_dialect._view import Item, Key, Level, Source, TokenView

_CLAUSE_WORDS = ('FROM', 'WHERE', 'GROUP', 'HAVING', 'ORDER', 'LIMIT', 'FOR', 'INTO')
_JOIN_WORDS = frozenset({'NATURAL', 'INNER', 'CROSS', 'LEFT', 'RIGHT', 'OUTER', 'JOIN',
                         'STRAIGHT_JOIN'})  # fmt: skip
#: Keywords that can end an expression, so that a name after one is an alias.
_OPERAND_KEYWORDS = frozenset({'END', 'NULL', 'TRUE', 'FALSE'})


class StructureParser(TokenView):
    """Parse the query blocks of a statement whose tokens have their roles."""

    def parse_statement(
        self, head: str
    ) -> tuple[StatementClass, int | None, str | None, tuple[str, ...]]:
        """Parse a ``SELECT``, ``INSERT``, ``UPDATE`` or ``DELETE`` into `levels`.

        Parameters:
            head: The statement's first word, upper-cased.

        Returns:
            The statement's class, and for an ``INSERT ... SELECT`` the position of its
            ``SELECT``, its target table and the columns it names.

        Raises:
            RefusedError: For a statement shape no rule covers.
        """
        if head == 'SELECT':
            self.parse_level(0, len(self.sig), None)
            return StatementClass.READ, None, None, ()
        if head == 'INSERT':
            return self._parse_insert()
        if head in {'UPDATE', 'DELETE'}:
            self._parse_write(head)
            return StatementClass.WRITE, None, None, ()
        raise RefusedError('unsupported_statement', head)

    def _order_keys(self, order_at: int, end: int) -> list[Key]:
        """Read the keys of the ``ORDER BY`` at a position, up to ``end``."""
        if self.keyword(order_at + 1) != 'BY':
            raise RefusedError('unsupported_statement', 'ORDER without BY')
        keys = []
        for first, last in self.split(order_at + 2, end):
            direction = self.keyword(last - 1)
            if direction in {'ASC', 'DESC'} and last - first > 1:
                keys.append(Key(first, last - 1, last - 1, descending=direction == 'DESC'))
            else:
                keys.append(Key(first, last, None, descending=False))
        return keys

    def scan_group(self, opening: int, level: Level) -> None:
        """Parse a parenthesized group: a subquery, a window's ``ORDER BY``, or groups in it.

        Parameters:
            opening: The ``(``'s position.
            level: The query block the group belongs to.
        """
        closing = self.match[opening]
        if self.keyword(opening + 1) == 'SELECT':
            self.parse_level(opening + 1, closing, level)
            return
        order_at = None
        position = opening + 1
        while position < closing:
            if position in self.match:
                self.scan_group(position, level)
                position = self.match[position] + 1
                continue
            if self.keyword(position) == 'ORDER' and self.keyword(opening - 1) == 'OVER':
                order_at = position
            position += 1
        if order_at is not None:
            end = next(
                (p for p in range(order_at, closing) if self.keyword(p) in {'ROWS', 'RANGE'}),
                closing,
            )
            level.window_keys.extend(self._order_keys(order_at, end))

    def parse_level(self, start: int, end: int, parent: Level | None) -> Level:
        """Parse the query block from the ``SELECT`` at ``start`` to ``end``.

        Raises:
            RefusedError: ``select_into``, or a shape no rule covers.
        """
        level = Level(parent=parent, start=start, end=end)
        self.levels.append(level)
        self.level_starts[start] = level
        position = start + 1
        while self.keyword(position) in {'DISTINCT', 'ALL', 'STRAIGHT_JOIN'}:
            if self.keyword(position) == 'DISTINCT':
                level.distinct = position
            elif self.keyword(position) == 'STRAIGHT_JOIN':
                self.set_text(position, '')
                self.rules.add('straight_join')
            position += 1
        clauses: dict[str, int] = {}
        scan = position
        while scan < end:
            if scan in self.match:
                self.scan_group(scan, level)
                scan = self.match[scan] + 1
                continue
            word = self.keyword(scan)
            if word in _CLAUSE_WORDS and word not in clauses:
                clauses[word] = scan
            scan += 1
        if 'INTO' in clauses:
            raise RefusedError('select_into')
        bounds = [*sorted(clauses.values()), end]
        level.items = [self._item(a, b) for a, b in self.split(position, bounds[0])]
        for word, at in clauses.items():
            clause_end = next(b for b in bounds if b > at)
            if word == 'FROM':
                self._parse_sources(at + 1, clause_end, level)
            elif word in {'GROUP', 'HAVING'}:
                level.grouped = True
            elif word == 'ORDER':
                level.order_at = at
                level.keys = self._order_keys(at, clause_end)
        return level

    def _item(self, start: int, end: int) -> Item:
        """Read a select-list item and its output name."""
        if end - start > 2 and self.keyword(end - 2) == 'AS':
            return Item(start, end - 2, self.token(end - 1).value)
        reference = self.column_reference(start, end)
        if reference is not None:
            return Item(start, end, reference[-1])
        if end - start > 1 and self.is_identifier(end - 1) and self._ends_operand(end - 2):
            return Item(start, end - 1, self.token(end - 1).value)
        return Item(start, end, None)

    def _ends_operand(self, position: int) -> bool:
        """Say whether the token at a position can end an expression."""
        return (
            self.is_identifier(position)
            or self.is_punctuation(position, ')')
            or self.token(position).kind in {TokenKind.NUMBER, TokenKind.STRING}
            or self.keyword(position) in _OPERAND_KEYWORDS
        )

    def _table_name(self, position: int) -> tuple[str, int]:
        """Read a table name at a position; return it and the position after it.

        Raises:
            RefusedError: ``foreign_schema`` for another schema than the profile's.
        """
        if not self.is_identifier(position):
            raise RefusedError('unsupported_statement', 'a table name expected')
        if self.is_punctuation(position + 1, '.') and self.is_identifier(position + 2):
            self.check_schema(self.token(position).value)
            return self.token(position + 2).value, position + 3
        return self.token(position).value, position + 1

    def _parse_sources(self, start: int, end: int, level: Level) -> None:
        """Read a ``FROM`` clause's sources, marking those an outer join can fill with NULL,
        and rewrite the joins PostgreSQL reads differently."""
        position = start
        join: tuple[int, int] | None = None
        since_comma = len(level.sources)
        while position < end:
            words = [] if join is None else [self.keyword(p) for p in range(*join)]
            if 'RIGHT' in words:
                for source in level.sources[since_comma:]:
                    source.nullable = True
            position = self._parse_source(position, level)
            level.sources[-1].nullable = 'LEFT' in words
            has_condition = self.keyword(position) in {'ON', 'USING'}
            if join is not None:
                self._apply_join(join, words, has_condition=has_condition)
            if has_condition:
                position += 1
                while position < end and not (
                    self.keyword(position) in _JOIN_WORDS or self.is_punctuation(position, ',')
                ):
                    position = self.match.get(position, position) + 1
            if position >= end:
                return
            if self.is_punctuation(position, ','):
                join = None
                since_comma = len(level.sources)
                position += 1
                continue
            first = position
            while position < end and self.keyword(position) in _JOIN_WORDS:
                position += 1
            if position == first or self.keyword(position - 1) not in {'JOIN', 'STRAIGHT_JOIN'}:
                raise RefusedError('unsupported_statement', f'FROM at {self.token(first).text}')
            join = (first, position)

    def _parse_source(self, position: int, level: Level) -> int:
        """Read one source under its alias; return the position after it.

        Raises:
            RefusedError: ``parenthesized_join``, or a derived table without an alias.
        """
        if self.is_punctuation(position, '('):
            if self.keyword(position + 1) != 'SELECT':
                raise RefusedError('parenthesized_join')
            after = self.match[position] + 1
            if self.keyword(after) == 'AS':
                after += 1
            if not self.is_identifier(after):
                raise RefusedError('unsupported_statement', 'a derived table without an alias')
            derived = self.level_starts[position + 1]
            level.sources.append(Source(self.token(after).value, None, derived))
            return after + 1
        table, after = self._table_name(position)
        alias = table
        if self.keyword(after) == 'AS':
            after += 1
        if self.is_identifier(after):
            alias = self.token(after).value
            after += 1
        level.sources.append(Source(alias, table, None))
        return after

    def _apply_join(
        self, join: tuple[int, int], words: list[str | None], *, has_condition: bool
    ) -> None:
        """Rewrite a join operator PostgreSQL reads differently from MySQL."""
        replacement = None
        if 'STRAIGHT_JOIN' in words:
            replacement = 'INNER JOIN' if has_condition else 'CROSS JOIN'
            self.rules.add('straight_join')
        elif words in (['JOIN'], ['INNER', 'JOIN']) and not has_condition:
            replacement = 'CROSS JOIN'
            self.rules.add('join_condition')
        elif words == ['CROSS', 'JOIN'] and has_condition:
            replacement = 'INNER JOIN'
            self.rules.add('join_condition')
        if replacement is not None:
            self.set_text(join[0], replacement)
            for position in range(join[0] + 1, join[1]):
                self.set_text(position, '')

    def _parse_insert(self) -> tuple[StatementClass, int | None, str | None, tuple[str, ...]]:
        """Parse an ``INSERT``: with ``VALUES`` a plain write, with ``SELECT`` a write that
        reads.

        Raises:
            RefusedError: ``insert_without_into``, or a shape no rule covers.
        """
        if self.keyword(1) != 'INTO':
            raise RefusedError('insert_without_into')
        table, position = self._table_name(2)
        columns: tuple[str, ...] = ()
        if self.is_punctuation(position, '(') and self.keyword(position + 1) != 'SELECT':
            closing = self.match[position]
            parts = self.split(position + 1, closing)
            if any(b - a != 1 or not self.is_identifier(a) for a, b in parts):
                raise RefusedError('unsupported_statement', 'an INSERT column list')
            columns = tuple(self.token(a).value for a, _ in parts)
            position = closing + 1
        word = self.keyword(position)
        if word == 'SELECT':
            self.parse_level(position, len(self.sig), None)
            return StatementClass.WRITE_SELECT, position, table, columns
        if word != 'VALUES':
            raise RefusedError('unsupported_statement', 'INSERT without VALUES or SELECT')
        holder = Level(parent=None)
        for scan in range(position + 1, len(self.sig)):
            if scan in self.match and self._outermost(scan, position):
                self.scan_group(scan, holder)
        return StatementClass.WRITE, None, None, ()

    def _outermost(self, opening: int, start: int) -> bool:
        """Say whether a ``(`` after ``start`` lies inside no other group after it."""
        return not any(start < o < opening < c for o, c in self.match.items())

    def _parse_write(self, head: str) -> None:
        """Parse a single-table ``UPDATE`` or ``DELETE`` and the subqueries it holds.

        An ``UPDATE`` whose assignment reads a column an earlier assignment set is
        refused: MySQL reads the new value, PostgreSQL the old.

        Raises:
            RefusedError: ``multi_table_write``, ``write_order_or_limit``,
                ``qualified_set_column`` or ``update_assignment_order``.
        """
        position = 1
        if head == 'DELETE':
            if self.keyword(1) != 'FROM':
                raise RefusedError('multi_table_write')
            position = 2
        table, position = self._table_name(position)
        alias = table
        if self.keyword(position) == 'AS':
            position += 1
        if self.is_identifier(position):
            alias = self.token(position).value
            position += 1
        if self.is_punctuation(position, ',') or self.keyword(position) in _JOIN_WORDS | {'USING'}:
            raise RefusedError('multi_table_write')
        holder = Level(
            parent=None, start=0, end=len(self.sig), sources=[Source(alias, table, None)]
        )
        self.write_scope = holder
        scan = position
        set_end = len(self.sig)
        while scan < len(self.sig):
            if scan in self.match:
                self.scan_group(scan, holder)
                scan = self.match[scan] + 1
                continue
            word = self.keyword(scan)
            if word in {'ORDER', 'LIMIT'}:
                raise RefusedError('write_order_or_limit')
            if word == 'WHERE':
                set_end = min(set_end, scan)
            scan += 1
        if head == 'UPDATE':
            if self.keyword(position) != 'SET':
                raise RefusedError('unsupported_statement', 'UPDATE without SET')
            self._check_assignments(position + 1, set_end)

    def _check_assignments(self, start: int, end: int) -> None:
        """Refuse a qualified ``SET`` column, or one that reads an earlier assignment's."""
        assigned: set[str] = set()
        for first, last in self.split(start, end):
            if not (
                self.is_identifier(first) and last - first > 2 and self.token(first + 1).text == '='
            ):
                raise RefusedError('qualified_set_column')
            read = {
                self.token(p).value.lower() for p in range(first + 2, last) if self.is_identifier(p)
            }
            clash = sorted(read & assigned)
            if len(clash) > 0:
                raise RefusedError('update_assignment_order', clash[0])
            assigned.add(self.token(first).value.lower())
