"""Translate one captured statement: classify it, apply the token rules, rewrite its keys."""

from __future__ import annotations

from typing import TYPE_CHECKING

from benchmarks import query_capture
from benchmarks.pg_dialect._column_rules import ColumnRules
from benchmarks.pg_dialect._lexer import RefusedError, TokenKind, tokenize
from benchmarks.pg_dialect._profile import quote_identifier
from benchmarks.pg_dialect._result import FLAG_REGEX, Outcome, StatementClass, Translation

if TYPE_CHECKING:
    from benchmarks.pg_dialect._lexer import Token
    from benchmarks.pg_dialect._profile import TextProfile

#: The text the general log writes for a statement it did not record.
NOT_RECORDED_TEXT = 'None'

#: The MySQL replay's kinds, and the class each is here.
_CLASS_OF_KIND = {
    'read': StatementClass.READ,
    'write_select': StatementClass.WRITE_SELECT,
    'write': StatementClass.WRITE,
    'execute': StatementClass.SESSION_STATE,
    'create_temporary_select': StatementClass.SESSION_STATE,
    'skip': StatementClass.TRANSACTION_CONTROL,
    'record': StatementClass.DDL_OR_SHOW,
}
_TRANSLATED_CLASSES = frozenset(
    {StatementClass.READ, StatementClass.WRITE_SELECT, StatementClass.WRITE}
)
# Words passed through as keywords, some of them with a rule of their own.
_KEYWORDS = frozenset({
    'SELECT', 'DISTINCT', 'ALL', 'FROM', 'WHERE', 'AND', 'OR', 'NOT', 'IN', 'IS', 'NULL',
    'BETWEEN', 'EXISTS', 'ANY', 'SOME', 'AS', 'ON', 'USING', 'JOIN', 'INNER', 'LEFT',
    'RIGHT', 'OUTER', 'CROSS', 'NATURAL', 'GROUP', 'BY', 'ORDER', 'ASC', 'DESC', 'HAVING',
    'LIMIT', 'OFFSET', 'INSERT', 'INTO', 'VALUES', 'UPDATE', 'SET', 'DELETE', 'FOR',
    'SHARE', 'NOWAIT', 'SKIP', 'LOCKED', 'OF', 'OVER', 'PARTITION', 'ROWS', 'RANGE',
    'UNBOUNDED', 'PRECEDING', 'FOLLOWING', 'CURRENT', 'ROW', 'CASE', 'WHEN', 'THEN',
    'ELSE', 'END', 'TRUE', 'FALSE', 'ESCAPE', 'DEFAULT', 'STRAIGHT_JOIN', 'LIKE', 'RLIKE',
    'REGEXP', 'UTC_TIMESTAMP',
})  # fmt: skip
# Functions whose meaning is the same on both servers.
_FUNCTIONS = frozenset({
    'COUNT', 'MIN', 'MAX', 'ROW_NUMBER', 'RANK', 'DENSE_RANK', 'COALESCE', 'NULLIF',
    'UPPER', 'LOWER', 'ABS',
})  # fmt: skip
# Words refused by name, with the refusal's reason.
_REFUSED_WORDS = {
    **dict.fromkeys((
        'XOR', 'DIV', 'MOD', 'BINARY', 'COLLATE', 'INTERVAL', 'SOUNDS',
        'SQL_CALC_FOUND_ROWS', 'SQL_NO_CACHE', 'SQL_CACHE', 'SQL_SMALL_RESULT',
        'SQL_BIG_RESULT', 'SQL_BUFFER_RESULT', 'HIGH_PRIORITY', 'LOW_PRIORITY', 'DELAYED',
        'QUICK', 'DUPLICATE', 'LOCK', 'MATCH', 'AGAINST', 'ROLLUP', 'PROCEDURE', 'OUTFILE',
        'DUMPFILE', 'DUAL', 'DISTINCTROW', 'VALUE', 'SEPARATOR', 'SIGNED', 'UNSIGNED',
        'MEMBER', 'INDEX', 'KEY', 'IGNORE', 'USE', 'FORCE',
    ), 'mysql_keyword'),
    **dict.fromkeys((
        'NOW', 'CURRENT_TIMESTAMP', 'CURRENT_DATE', 'CURRENT_TIME', 'LOCALTIME',
        'LOCALTIMESTAMP', 'UTC_DATE', 'UTC_TIME', 'SYSDATE',
    ), 'time_function'),
    **dict.fromkeys(('UNION', 'INTERSECT', 'EXCEPT'), 'set_operation'),
    **dict.fromkeys(('WITH', 'LATERAL', 'WINDOW'), 'unsupported_construct'),
    'JSON_EXTRACT': 'json_extract',
}  # fmt: skip
_PORTABLE_OPERATORS = frozenset({'=', '<', '>', '<=', '>=', '<>', '!=', '+', '-', '*', '%'})
_HINT_KEYWORDS = frozenset({'SELECT', 'INSERT', 'UPDATE', 'DELETE', 'REPLACE'})
_INDEX_HINT_WORDS = frozenset({'IGNORE', 'USE', 'FORCE'})
_INDEX_HINT_SCOPE = frozenset({'FOR', 'JOIN', 'ORDER', 'GROUP', 'BY'})
#: ``UTC_TIMESTAMP()``: the statement's start, in UTC, without time zone, to the second.
_UTC_TIMESTAMP = "date_trunc('second', statement_timestamp() AT TIME ZONE 'UTC')"


def translate(text: str, profile: TextProfile) -> Translation:
    """Translate one captured MySQL statement for PostgreSQL.

    Parameters:
        text: The statement, as `benchmarks.query_capture.read_capture` returns it.
        profile: The text profile of the schema the statement runs on.

    Returns:
        The translation. Session state (including a ``SELECT`` of ``@@`` variables),
        transaction control, DDL, ``SHOW`` and the log's ``None`` come back
        `Outcome.NOT_REPLAYED`, their class's value the reason; a ``CREATE`` or ``DROP
        TEMPORARY TABLE`` comes back refused as ``temporary_table``. Any other statement
        comes back translated, or refused with a named reason.
    """
    kind = query_capture.classify(text)
    statement_class = _CLASS_OF_KIND[kind]
    if text.strip() == NOT_RECORDED_TEXT:
        statement_class = StatementClass.NOT_RECORDED
    base = Translation(
        mysql=text,
        mysql_kind=kind,
        statement_class=statement_class,
        outcome=Outcome.NOT_REPLAYED,
        reason=statement_class.value,
    )
    words = text.split(None, 2)
    if len(words) > 1 and words[1].upper() == 'TEMPORARY':
        return _refused(base, RefusedError('temporary_table', words[0].upper()))
    if statement_class not in _TRANSLATED_CLASSES:
        return base
    try:
        tokens = tokenize(text)
        if statement_class is StatementClass.READ and any(
            t.kind is TokenKind.VARIABLE and t.text.startswith('@@') for t in tokens
        ):
            return Translation(
                mysql=text,
                mysql_kind=kind,
                statement_class=StatementClass.SESSION_STATE,
                outcome=Outcome.NOT_REPLAYED,
                reason=StatementClass.SESSION_STATE.value,
            )
        return Translator(tokens, profile).run(base)
    except RefusedError as refusal:
        return _refused(base, refusal)


def _refused(base: Translation, refusal: RefusedError) -> Translation:
    """Return ``base`` refused for ``refusal``'s reason."""
    return Translation(
        mysql=base.mysql,
        mysql_kind=base.mysql_kind,
        statement_class=base.statement_class,
        outcome=Outcome.REFUSED,
        reason=refusal.reason,
        detail=refusal.detail,
    )


class Translator(ColumnRules):
    """Translate one statement's tokens.

    Attributes:
        hints: The MySQL text of every hint removed.
        timeout: The ``MAX_EXECUTION_TIME`` of the statement's own ``SELECT``, or None.
    """

    def __init__(self, tokens: list[Token], profile: TextProfile) -> None:
        """Prepare to translate.

        Parameters:
            tokens: The statement's tokens.
            profile: The text profile.
        """
        super().__init__(tokens, profile)
        self.hints: list[str] = []
        self.timeout: int | None = None

    def run(self, base: Translation) -> Translation:
        """Apply every rule and return the translation.

        Parameters:
            base: The statement's text, kind and class.

        Returns:
            The translation.

        Raises:
            RefusedError: The statement holds a construct no rule covers.
        """
        self._lexical_pass()
        head = self.token(0).value.upper()
        if head == 'REPLACE':
            raise RefusedError('replace_into')
        if head == 'CREATE':
            raise RefusedError('create_table_select')
        self.match_parentheses()
        position = 0
        while position < len(self.sig):
            position = self._classify(position)
        self.sig = [index for index in self.sig if self.roles[index] != 'removed']
        self.match_parentheses()
        statement_class, select_at, target, columns = self.parse_statement(head)
        self.refuse_enum_order()
        self.rewrite_likes()
        self.rewrite_sort_keys()
        return Translation(
            mysql=base.mysql,
            mysql_kind=base.mysql_kind,
            statement_class=statement_class,
            outcome=Outcome.TRANSLATED,
            sql=self.render(0, len(self.sig)),
            select=None if select_at is None else self.render(select_at, len(self.sig)),
            target_table=target,
            target_columns=columns,
            rules=tuple(sorted(self.rules)),
            flags=tuple(sorted(self.flags)),
            statement_timeout_ms=self.timeout,
            removed_hints=tuple(self.hints),
        )

    def _lexical_pass(self) -> None:
        """Remove comments, apply hint comments, and list the significant tokens.

        A ``/*+`` comment is a hint only straight after the keyword that opens a
        statement or query block, as in MySQL; elsewhere it is a comment.

        Raises:
            RefusedError: ``multiple_statements`` for a ``;``, ``optimizer_hint``, and
                ``write_select_hint`` for a hint on a write's own ``SELECT``.
        """
        last: Token | None = None
        depth = 0
        for index, token in enumerate(self.tokens):
            if token.kind in {TokenKind.COMMENT, TokenKind.HINT}:
                if (
                    token.kind is TokenKind.HINT
                    and last is not None
                    and last.kind is TokenKind.WORD
                    and last.value.upper() in _HINT_KEYWORDS
                ):
                    if (
                        depth == 0
                        and len(self.sig) > 1
                        and last.value.upper() == 'SELECT'
                        and self.tokens[self.sig[0]].value.upper() not in {'SELECT', 'WITH'}
                    ):
                        raise RefusedError('write_select_hint')
                    self._apply_hint(token, statement_head=len(self.sig) == 1)
                else:
                    self.rules.add('comments')
                self.out[index] = ' '
            elif token.kind is not TokenKind.SPACE:
                if token.kind is TokenKind.PUNCTUATION and token.text == ';':
                    raise RefusedError('multiple_statements')
                if token.kind is TokenKind.PUNCTUATION and token.text in {'(', ')'}:
                    depth += 1 if token.text == '(' else -1
                self.sig.append(index)
                last = token

    def _apply_hint(self, token: Token, *, statement_head: bool) -> None:
        """Remove an optimizer hint comment, keeping ``MAX_EXECUTION_TIME``'s value.

        MySQL honors ``MAX_EXECUTION_TIME`` only on a statement's own ``SELECT``; on a
        subquery or a write it ignores it, and so is its value ignored here.

        Raises:
            RefusedError: ``optimizer_hint`` for any other hint, or a malformed one.
        """
        inner = [t for t in tokenize(token.text[3:-2]) if t.kind is not TokenKind.SPACE]
        position = 0
        while position < len(inner):
            name = inner[position].value.upper()
            shape = [t.text for t in inner[position + 1 : position + 4]]
            if name != 'MAX_EXECUTION_TIME' or len(shape) < 3:
                raise RefusedError('optimizer_hint', name)
            if shape[0] != '(' or shape[2] != ')' or not shape[1].isdigit():
                raise RefusedError('optimizer_hint', name)
            if statement_head and self.tokens[self.sig[0]].value.upper() == 'SELECT':
                self.timeout = int(shape[1])
            position += 4
        self.rules.add('max_execution_time_hint')
        self.hints.append(token.text)

    def _classify(self, position: int) -> int:
        """Give the token at a position its role and apply its token rule.

        Returns:
            The position to continue from.

        Raises:
            RefusedError: For a word, operator, variable or literal no rule covers.
        """
        index = self.sig[position]
        token = self.tokens[index]
        if token.kind is TokenKind.WORD:
            return self._classify_word(position, token.value.upper())
        if token.kind is TokenKind.IDENTIFIER:
            self._identifier(index)
        elif token.kind is TokenKind.STRING:
            following = self.token(position + 1) if position + 1 < len(self.sig) else None
            if following is not None and following.kind is TokenKind.STRING:
                raise RefusedError('adjacent_string_literals')
            if '\x00' in token.value:
                raise RefusedError('nul_in_string')
            self.out[index] = "'" + token.value.replace("'", "''") + "'"
            if self.out[index] != token.text:
                self.rules.add('string_literals')
        elif token.kind is TokenKind.NUMBER and 'e' in token.text.lower():
            self.out[index] = f'CAST({token.text} AS double precision)'
            self.rules.add('double_literal')
        elif token.kind is TokenKind.VARIABLE:
            reason = 'system_variable' if token.text.startswith('@@') else 'user_variable'
            raise RefusedError(reason, token.text)
        elif token.kind is TokenKind.OPERATOR and token.text not in _PORTABLE_OPERATORS:
            if token.text in {'->', '->>'}:
                raise RefusedError('json_operator', token.text)
            raise RefusedError('division' if token.text == '/' else 'mysql_operator', token.text)
        return position + 1

    def _identifier(self, index: int) -> None:
        """Render the token at an index as a quoted identifier."""
        self.roles[index] = 'identifier'
        self.out[index] = quote_identifier(self.tokens[index].value)
        self.rules.add('quote_identifiers')

    def _classify_word(self, position: int, word: str) -> int:
        """Classify a word as a keyword, a function or an identifier, applying its rule.

        A word that is no keyword is a function when ``(`` follows it, except after
        ``INSERT``, ``INTO``, ``AS`` or a ``.``, where it names a table or a derived
        table's columns; otherwise it is an identifier. An identifier that spells a keyword must be backquoted, as MySQL
        requires of its reserved words.

        Returns:
            The position to continue from.
        """
        index = self.sig[position]
        following = self.token(position + 1).text if position + 1 < len(self.sig) else ''
        if word in _INDEX_HINT_WORDS and following.upper() in {'INDEX', 'KEY'}:
            return self._remove_index_hint(position)
        if word in _REFUSED_WORDS:
            raise RefusedError(_REFUSED_WORDS[word], word)
        if word in _KEYWORDS:
            self.roles[index] = 'keyword'
            return self._keyword_rule(position, word, following)
        names_table = self.keyword(position - 1) in {'INSERT', 'INTO', 'AS'} or self.is_punctuation(
            position - 1, '.'
        )
        if following == '(' and not names_table:
            if word not in _FUNCTIONS:
                raise RefusedError('unknown_function', word)
            self.roles[index] = 'function'
            return position + 1
        self._identifier(index)
        return position + 1

    def _keyword_rule(self, position: int, word: str, following: str) -> int:
        """Apply the rule of a keyword that has one; return the position to continue from."""
        if word in {'RLIKE', 'REGEXP'}:
            negated = self.keyword(position - 1) == 'NOT'
            if negated:
                self.set_text(position - 1, '')
            self.set_text(position, '!~*' if negated else '~*')
            self.rules.add('regexp')
            self.flags.add(FLAG_REGEX)
        elif word == 'LIKE':
            self.likes.append(self.sig[position])
        elif word == 'UTC_TIMESTAMP':
            return self._utc_timestamp(position, following)
        elif word == 'LIMIT' and self.is_punctuation(position + 2, ','):
            if position + 3 >= len(self.sig):
                raise RefusedError('unsupported_statement', 'LIMIT offset without a count')
            offset, count = self.token(position + 1).text, self.token(position + 3).text
            self.set_text(position + 1, count)
            self.set_text(position + 2, ' OFFSET')
            self.set_text(position + 3, offset)
            self.rules.add('limit_offset_comma')
        return position + 1

    def _remove(self, start: int, end: int) -> None:
        """Remove the tokens at positions ``start`` to ``end`` (exclusive)."""
        for position in range(start, end):
            self.set_text(position, '')
            self.roles[self.sig[position]] = 'removed'

    def _remove_index_hint(self, position: int) -> int:
        """Remove ``IGNORE|USE|FORCE INDEX|KEY [FOR ...] (...)`` at a position.

        Returns:
            The position after it.

        Raises:
            RefusedError: ``mysql_keyword`` when no index list follows.
        """
        word = self.token(position).value.upper()
        end = position + 2
        while end < len(self.sig) and self.token(end).value.upper() in _INDEX_HINT_SCOPE:
            end += 1
        if end not in self.match:
            raise RefusedError('mysql_keyword', word)
        end = self.match[end] + 1
        self.hints.append(self.render(position, end))
        self._remove(position, end)
        self.rules.add('index_hint')
        return end

    def _utc_timestamp(self, position: int, following: str) -> int:
        """Translate ``UTC_TIMESTAMP`` or ``UTC_TIMESTAMP()``.

        Raises:
            RefusedError: ``utc_timestamp_precision`` for ``UTC_TIMESTAMP(n)``.
        """
        end = position + 1
        if following == '(':
            if not self.is_punctuation(position + 2, ')'):
                raise RefusedError('utc_timestamp_precision')
            self._remove(position + 1, position + 3)
            end = position + 3
        self.set_text(position, _UTC_TIMESTAMP)
        self.rules.add('utc_timestamp')
        return end
