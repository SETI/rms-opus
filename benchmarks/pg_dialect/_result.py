"""What a translation is: its classes, outcomes, rules, flags and result."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

#: Every rule a translation can record, with what it does.
RULES = {
    'quote_identifiers': 'backquoted and bare identifiers become double-quoted, exact case',
    'string_literals': 'a string literal is re-rendered so PostgreSQL reads the same value',
    'double_literal': 'a number with an exponent, a DOUBLE in MySQL, is cast to double precision',
    'comments': 'a comment, or a hint comment where MySQL ignores it, is removed',
    'max_execution_time_hint': 'the MAX_EXECUTION_TIME hint is removed; its value is kept',
    'index_hint': 'IGNORE, USE or FORCE INDEX is removed',
    'straight_join': 'STRAIGHT_JOIN becomes an inner join, or is dropped as a SELECT modifier',
    'join_condition': 'a join without ON is a CROSS JOIN, a CROSS JOIN with ON an INNER JOIN',
    'utc_timestamp': "UTC_TIMESTAMP() becomes the statement's start in UTC, to the second",
    'like_to_ilike': 'LIKE becomes ILIKE',
    'like_upper': 'LIKE on a column of class upper becomes upper(column) LIKE upper(pattern)',
    'regexp': 'REGEXP and RLIKE become ~*, whose regular-expression dialect differs',
    'limit_offset_comma': 'LIMIT offset, count becomes LIMIT count OFFSET offset',
    'nulls_order': 'a key that can be NULL sorts NULLs first ascending, last descending',
    'text_sort_upper': 'a key on a column whose order "C" does not reproduce sorts by upper()',
    'text_sort_differs': 'a key on a column whose order nothing reproduces is left as it is',
    'text_sort_unmeasured': 'a key on a text column the profile could not measure is left',
    'sort_key_alias_case': 'a key naming a select-list item in another case is written as named',
    'distinct_as_group_by': 'SELECT DISTINCT becomes GROUP BY so an upper() key is allowed',
}

#: Every reason a statement can be refused for, with what it names.
REFUSALS = {
    'lex_error': 'an unterminated quote or comment, unbalanced parentheses, or a stray character',
    'executable_comment': 'a /*! comment, whose text MySQL executes',
    'hex_literal': 'a 0x or 0b literal',
    'prefixed_string_literal': "X'..', N'..' or a character-set introducer",
    'multiple_statements': 'a ; inside the statement',
    'optimizer_hint': 'an optimizer hint other than MAX_EXECUTION_TIME',
    'write_select_hint': (
        "an optimizer hint on a write's own SELECT, which MySQL honors on that SELECT "
        'timed alone and not on the write'
    ),
    'mysql_keyword': 'a MySQL-only keyword no rule translates',
    'time_function': "a function of the session's clock or time zone",
    'set_operation': 'UNION, INTERSECT or EXCEPT',
    'unsupported_construct': 'WITH, LATERAL or a named WINDOW',
    'json_extract': 'JSON_EXTRACT',
    'json_operator': 'the -> or ->> operator',
    'unknown_function': 'a function not known to mean the same on both servers',
    'system_variable': 'an @@ variable outside a session-state SELECT',
    'user_variable': 'an @ variable',
    'mysql_operator': 'an operator that means something else on PostgreSQL, or nothing',
    'division': '/, which is decimal in MySQL and truncating between integers in PostgreSQL',
    'adjacent_string_literals': 'two string literals in a row, which MySQL concatenates',
    'nul_in_string': 'a NUL character, which PostgreSQL text cannot hold',
    'utc_timestamp_precision': 'UTC_TIMESTAMP with a precision',
    'replace_into': 'REPLACE',
    'create_table_select': 'CREATE TABLE ... SELECT',
    'temporary_table': 'CREATE or DROP TEMPORARY TABLE',
    'unsupported_statement': 'a statement or clause shape the translator does not parse',
    'select_into': 'SELECT ... INTO',
    'parenthesized_join': 'a parenthesized join in FROM',
    'foreign_schema': "a schema other than the profile's",
    'insert_without_into': 'INSERT without INTO',
    'multi_table_write': 'an UPDATE or DELETE of several tables',
    'write_order_or_limit': 'ORDER BY or LIMIT on an UPDATE or DELETE',
    'qualified_set_column': 'an UPDATE assignment to a qualified column',
    'update_assignment_order': 'an UPDATE assignment reading a column an earlier one set',
    'sort_key_expression': 'a sort key that is an expression over columns',
    'sort_key_unresolved': 'a sort key naming no source, item or column in scope',
    'sort_key_ambiguous': 'a sort key naming a column of two sources, or two items',
    'sort_key_unknown_column': 'a sort key on a column the text profile does not list',
    'sort_key_ordinal_star': 'an ordinal sort key in a block whose select list holds * or x.*',
    'distinct_sort_key': 'an upper() key on a SELECT DISTINCT that cannot become GROUP BY',
    'like_escape_letter': (
        'a LIKE on an upper() column whose ESCAPE character is a letter, which upper() would change'
    ),
    'enum_order_comparison': (
        'an enum column compared by <, <=, >, >= or BETWEEN, which MySQL does by its string '
        'and PostgreSQL by member position'
    ),
    'enum_min_max': (
        'MIN or MAX of an enum column, which MySQL takes by its string and PostgreSQL by '
        'member position'
    ),
    'enum_number_comparison': (
        'an enum column beside =, <> or != and a number, a comparison or an assignment, '
        'which MySQL reads as a member index and PostgreSQL refuses'
    ),
    'enum_order_unresolved': (
        "a derived table's expression compared by <, <=, >, >= or BETWEEN, or inside MIN "
        'or MAX, which may carry an enum whose order the two servers take differently'
    ),
}

#: The translation may order rows differently from MySQL (`RULES` ``text_sort_differs``
#: and ``text_sort_unmeasured``).
FLAG_ORDER = 'order_may_differ'
#: The translation matches a regular expression in another dialect (`RULES` ``regexp``).
FLAG_REGEX = 'regex_dialect_differs'


class StatementClass(StrEnum):
    """What a captured statement is.

    ``read``, ``write_select`` and ``write`` are the MySQL replay's own kinds
    (`benchmarks.query_capture.classify`); the other classes are statements it executes,
    skips or records without replaying, named for what they are.
    """

    READ = 'read'
    WRITE_SELECT = 'write_select'
    WRITE = 'write'
    SESSION_STATE = 'session_state'
    TRANSACTION_CONTROL = 'transaction_control'
    DDL_OR_SHOW = 'ddl_or_show'
    NOT_RECORDED = 'not_recorded'


class Outcome(StrEnum):
    """Whether a statement was translated."""

    TRANSLATED = 'translated'
    NOT_REPLAYED = 'not_replayed'
    REFUSED = 'refused'


@dataclass(frozen=True)
class Translation:
    """What `benchmarks.pg_dialect.translate` made of one captured statement.

    Attributes:
        mysql: The captured statement.
        mysql_kind: How the MySQL replay replays it (`benchmarks.query_capture.classify`).
        statement_class: What it is.
        outcome: Whether it was translated.
        sql: The PostgreSQL statement, when translated.
        select: For a `StatementClass.WRITE_SELECT`, the PostgreSQL ``SELECT`` it reads.
        target_table: For a `StatementClass.WRITE_SELECT`, the table it writes.
        target_columns: For a `StatementClass.WRITE_SELECT`, the columns it names.
        rules: The rules (`RULES`) that changed it, sorted.
        flags: What the translation may not reproduce (`FLAG_ORDER`, `FLAG_REGEX`).
        reason: Why it is not replayed (its class's value) or why it was refused.
        detail: What in the statement a refusal names, or None.
        statement_timeout_ms: The ``MAX_EXECUTION_TIME`` its own ``SELECT`` carried, for a
            runner to set as ``statement_timeout``, or None.
        removed_hints: The MySQL text of every optimizer or index hint removed.
    """

    mysql: str
    mysql_kind: str
    statement_class: StatementClass
    outcome: Outcome
    sql: str | None = None
    select: str | None = None
    target_table: str | None = None
    target_columns: tuple[str, ...] = ()
    rules: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    reason: str | None = None
    detail: str | None = None
    statement_timeout_ms: int | None = None
    removed_hints: tuple[str, ...] = ()
