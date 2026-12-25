"""How captured MySQL statements are lexed, classified and translated for PostgreSQL."""

import json
import runpy
import sys
from pathlib import Path

import pytest

from benchmarks import query_capture
from benchmarks.pg_dialect import (
    FLAG_ORDER,
    FLAG_REGEX,
    RULES,
    ColumnOrder,
    ColumnProfile,
    Outcome,
    RefusedError,
    StatementClass,
    TextProfile,
    TokenKind,
    Translation,
    count,
    format_counts,
    main,
    quote_identifier,
    session_settings,
    tokenize,
    translate,
)

REPOSITORY = Path(__file__).resolve().parents[2]
CAPTURE = REPOSITORY / 'benchmarks' / 'scenarios' / 'queries.sql'
TABLE_SCHEMAS = REPOSITORY / 'src' / 'opus_import' / 'table_schemas'
SCHEMA = 'bench_x'


def _column(order: str, *, nullable: bool) -> dict[str, object]:
    """Return one column's entry in a profile's JSON form."""
    return {'order': order, 'nullable': nullable}


PROFILE_JSON = {
    'schema': SCHEMA,
    'tables': {
        't': {
            'id': _column('not_text', nullable=False),
            'name': _column('upper', nullable=True),
            'code': _column('bytes', nullable=False),
            'note': _column('differs', nullable=True),
            'n': _column('not_text', nullable=True),
            'order': _column('not_text', nullable=True),
            'we"ird': _column('bytes', nullable=False),
            'state': _column('enum', nullable=True),
            'blank': _column('unmeasured', nullable=True),
        },
        'u': {
            'id': _column('not_text', nullable=False),
            't_id': _column('not_text', nullable=False),
            'label': _column('upper', nullable=False),
        },
        'search_results': {
            'search_id': _column('not_text', nullable=False),
            'sort_order': _column('not_text', nullable=False),
            'obs_general_id': _column('not_text', nullable=False),
        },
    },
}
PROFILE = TextProfile.from_json(json.dumps(PROFILE_JSON))
EMPTY_PROFILE = TextProfile(schema=SCHEMA)


def _sql(text: str) -> str:
    """Translate a statement that must translate, and return its PostgreSQL text."""
    translation = translate(text, PROFILE)
    assert translation.outcome is Outcome.TRANSLATED, translation
    assert translation.sql is not None
    return translation.sql


# ---------------------------------------------------------------------------- lexer


@pytest.mark.parametrize(
    ('text', 'kind', 'value'),
    [
        (r"'a\'b\\c'", TokenKind.STRING, "a'b\\c"),
        ("'it''s'", TokenKind.STRING, "it's"),
        (r"'%COISS\\_%'", TokenKind.STRING, r'%COISS\_%'),
        (r"'%COISS\_%'", TokenKind.STRING, r'%COISS\_%'),
        (r"'50\%'", TokenKind.STRING, r'50\%'),
        (r"'\n\t\0\Z\q'", TokenKind.STRING, '\n\t\x00\x1aq'),
        ('"say ""hi"""', TokenKind.STRING, 'say "hi"'),
        ("'a`b'", TokenKind.STRING, 'a`b'),
        ('`a``b`', TokenKind.IDENTIFIER, 'a`b'),
        ('`we"ird`', TokenKind.IDENTIFIER, 'we"ird'),
        ('`a\\b`', TokenKind.IDENTIFIER, 'a\\b'),
        ('1.5e0', TokenKind.NUMBER, '1.5e0'),
        ('.5', TokenKind.NUMBER, '.5'),
        ('540.', TokenKind.NUMBER, '540.'),
        ('1e-3', TokenKind.NUMBER, '1e-3'),
        (
            '@@SESSION.innodb_lock_wait_timeout',
            TokenKind.VARIABLE,
            '@@SESSION.innodb_lock_wait_timeout',
        ),
        ("@'x'", TokenKind.VARIABLE, "@'x'"),
        ('/*+ MAX_EXECUTION_TIME(5) */', TokenKind.HINT, '/*+ MAX_EXECUTION_TIME(5) */'),
        ('/* note */', TokenKind.COMMENT, '/* note */'),
        ('# note', TokenKind.COMMENT, '# note'),
        ('-- note', TokenKind.COMMENT, '-- note'),
        ('<=>', TokenKind.OPERATOR, '<=>'),
        ('élan', TokenKind.WORD, 'élan'),
    ],
)
def test_a_lone_token_lexes_with_its_value(text: str, kind: TokenKind, value: str) -> None:
    """Strings resolve MySQL's escapes and doubled quotes; other tokens keep their text."""
    [token] = tokenize(text)
    assert (token.kind, token.value) == (kind, value)


def test_tokens_join_back_into_the_statement() -> None:
    """Whitespace and comments are tokens, so nothing of the statement is lost."""
    text = "SELECT /*+ X(1) */ `a`.b, 'c''d' -- e\nFROM t # f\nWHERE x>=.5"
    assert ''.join(token.text for token in tokenize(text)) == text


def test_two_dashes_without_a_space_are_two_minus_signs() -> None:
    """MySQL starts a comment at ``--`` only when a space follows."""
    kinds = [token.kind for token in tokenize('5--1')]
    assert kinds == [TokenKind.NUMBER, TokenKind.OPERATOR, TokenKind.OPERATOR, TokenKind.NUMBER]


def test_a_dot_after_a_name_qualifies_it() -> None:
    """``t.5`` is no number; ``.5`` after an operator is."""
    texts = [token.text for token in tokenize('t.5 = .5')]
    assert texts == ['t', '.', '5', ' ', '=', ' ', '.5']


@pytest.mark.parametrize(
    ('text', 'reason'),
    [
        ("'open", 'lex_error'),
        ('/* open', 'lex_error'),
        ('`open', 'lex_error'),
        ('1abc', 'lex_error'),
        ('a ? b', 'lex_error'),
        ('/*!50000 SELECT */', 'executable_comment'),
        ('0x1F', 'hex_literal'),
        ("X'AB'", 'prefixed_string_literal'),
        ("_utf8mb4'x'", 'prefixed_string_literal'),
    ],
)
def test_the_lexer_refuses_what_it_cannot_read(text: str, reason: str) -> None:
    """Each refusal names its reason."""
    with pytest.raises(RefusedError, match=f'^{reason}') as caught:
        tokenize(text)
    assert caught.value.reason == reason


# ------------------------------------------------------------------- text profile


def test_a_profile_reads_its_json_form() -> None:
    """Columns match without regard to case; tables match exactly."""
    assert PROFILE.column('t', 'NAME') == ColumnProfile(ColumnOrder.UPPER, nullable=True)


def test_a_profile_does_not_know_an_unlisted_table() -> None:
    """An unlisted table has no columns."""
    assert PROFILE.column('T', 'name') is None


def test_a_profile_loads_from_a_file(tmp_path: Path) -> None:
    """`TextProfile.load` reads the same form from disk."""
    path = tmp_path / 'profile.json'
    path.write_text(json.dumps(PROFILE_JSON), encoding='utf-8')
    assert TextProfile.load(path) == PROFILE


@pytest.mark.parametrize(
    ('data', 'message'),
    [
        ([], '"schema" must be a string'),
        ({'schema': '', 'tables': {}}, 'non-empty "schema"'),
        ({'schema': 's'}, '"tables" object'),
        ({'schema': 's', 'tables': {'t': []}}, "table 't' must be an object"),
        ({'schema': 's', 'tables': {'t': {'c': 'upper'}}}, 'bad entry for t.c'),
        (
            {'schema': 's', 'tables': {'t': {'c': {'order': 'lower', 'nullable': True}}}},
            'bad entry for t.c',
        ),
        ({'schema': 's', 'tables': {'t': {'c': {'order': 'bytes'}}}}, 'bad entry for t.c'),
    ],
)
def test_a_malformed_profile_is_rejected(data: object, message: str) -> None:
    """The message names what is wrong."""
    with pytest.raises(ValueError, match=message):
        TextProfile.from_json(json.dumps(data))


def test_session_settings_select_the_schema_and_the_literal_rules() -> None:
    """The search path finds unqualified tables; literals and times read as on MySQL."""
    assert session_settings('bench_"x') == (
        'SET search_path TO "bench_""x"',
        'SET standard_conforming_strings TO on',
        "SET TIME ZONE 'UTC'",
    )


def test_an_identifier_is_quoted_in_its_exact_case() -> None:
    """A ``"`` inside is doubled."""
    assert quote_identifier('Mixed"Case') == '"Mixed""Case"'


# ------------------------------------------------------------------ classification


@pytest.mark.parametrize(
    ('text', 'statement_class'),
    [
        ('None', StatementClass.NOT_RECORDED),
        ('commit', StatementClass.TRANSACTION_CONTROL),
        ('START TRANSACTION', StatementClass.TRANSACTION_CONTROL),
        ('set autocommit=0', StatementClass.SESSION_STATE),
        ('SET SESSION innodb_lock_wait_timeout = 50', StatementClass.SESSION_STATE),
        ('SET NAMES utf8mb4', StatementClass.SESSION_STATE),
        ('SELECT @@SESSION.innodb_lock_wait_timeout', StatementClass.SESSION_STATE),
        (
            "SELECT VERSION(),\n  @@sql_mode, CONVERT_TZ('a', 'b', 'c')",
            StatementClass.SESSION_STATE,
        ),
        ('SHOW FULL TABLES', StatementClass.DDL_OR_SHOW),
        ('CREATE TABLE x (id INT)', StatementClass.DDL_OR_SHOW),
    ],
)
def test_a_statement_that_is_not_replayed_says_why(
    text: str, statement_class: StatementClass
) -> None:
    """Its reason is its class, and it carries no PostgreSQL text."""
    translation = translate(text, PROFILE)
    assert (
        translation.statement_class,
        translation.outcome,
        translation.reason,
        translation.sql,
    ) == (
        statement_class,
        Outcome.NOT_REPLAYED,
        statement_class.value,
        None,
    )


@pytest.mark.parametrize(
    'text',
    [
        'CREATE TEMPORARY TABLE x (id INT)',
        'DROP TEMPORARY TABLE x',
        'CREATE TEMPORARY TABLE x SELECT 1',
    ],
)
def test_a_temporary_table_is_refused(text: str) -> None:
    """Connection-state DDL would need the column types translated."""
    assert translate(text, PROFILE).reason == 'temporary_table'


def test_the_mysql_replays_kind_is_kept() -> None:
    """Each translation records how the MySQL replay replays the same statement."""
    text = 'SELECT @@SESSION.x'
    assert translate(text, PROFILE).mysql_kind == query_capture.classify(text)


def test_an_insert_select_comes_back_with_its_target_and_its_select() -> None:
    """A runner can build the SELECT into a scratch table of its own."""
    translation = translate(
        'INSERT INTO `search_results` (`search_id`,`sort_order`,`obs_general_id`) '
        'SELECT 7,ROW_NUMBER() OVER (ORDER BY `t`.`n` ASC,`t`.`id` ASC),`t`.`id` FROM `t`',
        PROFILE,
    )
    assert (
        translation.statement_class,
        translation.target_table,
        translation.target_columns,
        translation.select,
    ) == (
        StatementClass.WRITE_SELECT,
        'search_results',
        ('search_id', 'sort_order', 'obs_general_id'),
        'SELECT 7,ROW_NUMBER() OVER (ORDER BY "t"."n" ASC NULLS FIRST,"t"."id" ASC),"t"."id" '
        'FROM "t"',
    )


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        (
            "INSERT INTO `t` (`id`, `code`) VALUES (1, 'a'), (2, 'b')",
            """INSERT INTO "t" ("id", "code") VALUES (1, 'a'), (2, 'b')""",
        ),
        (
            "INSERT INTO t VALUES ((SELECT MAX(u.id) FROM u), 'x')",
            """INSERT INTO "t" VALUES ((SELECT MAX("u"."id") FROM "u"), 'x')""",
        ),
        (
            'UPDATE user_searches SET result_count = 3, last_used_at = UTC_TIMESTAMP() WHERE id = 9',
            'UPDATE "user_searches" SET "result_count" = 3, "last_used_at" = '
            "date_trunc('second', statement_timestamp() AT TIME ZONE 'UTC') WHERE \"id\" = 9",
        ),
        ('DELETE FROM `t` WHERE `t`.`id` = 4', 'DELETE FROM "t" WHERE "t"."id" = 4'),
    ],
)
def test_a_plain_write_is_translated(text: str, expected: str) -> None:
    """``INSERT ... VALUES``, single-table ``UPDATE`` and ``DELETE``."""
    translation = translate(text, PROFILE)
    assert (translation.statement_class, translation.sql) == (StatementClass.WRITE, expected)


# -------------------------------------------------------------------- token rules


@pytest.mark.parametrize(
    ('text', 'expected', 'rule'),
    [
        ('SELECT `t`.`order` FROM `t`', 'SELECT "t"."order" FROM "t"', 'quote_identifiers'),
        ('SELECT `we"ird` FROM t', 'SELECT "we""ird" FROM "t"', 'quote_identifiers'),
        ('SELECT MixedCase FROM t', 'SELECT "MixedCase" FROM "t"', 'quote_identifiers'),
        (
            "SELECT 1 FROM t WHERE code = 'a`b'",
            """SELECT 1 FROM "t" WHERE "code" = 'a`b'""",
            'quote_identifiers',
        ),
        (
            r"SELECT 1 FROM t WHERE code = 'a\'b'",
            """SELECT 1 FROM "t" WHERE "code" = 'a''b'""",
            'string_literals',
        ),
        (r"SELECT 'x\\y'", r"SELECT 'x\y'", 'string_literals'),
        ('SELECT "dq"', "SELECT 'dq'", 'string_literals'),
        ('SELECT 1.5e0, 2', 'SELECT CAST(1.5e0 AS double precision), 2', 'double_literal'),
        ('SELECT 1 /* why */ FROM t', 'SELECT 1 FROM "t"', 'comments'),
        ('SELECT 1 -- why', 'SELECT 1', 'comments'),
        (
            "SELECT 1 FROM t WHERE code LIKE 'a%' AND code NOT LIKE 'b%'",
            """SELECT 1 FROM "t" WHERE "code" ILIKE 'a%' AND "code" NOT ILIKE 'b%'""",
            'like_to_ilike',
        ),
        (
            "SELECT 1 FROM t WHERE code LIKE '%COISS\\\\_%'",
            r"""SELECT 1 FROM "t" WHERE "code" ILIKE '%COISS\_%'""",
            'string_literals',
        ),
        (
            'SELECT id FROM t LIMIT 10, 20',
            'SELECT "id" FROM "t" LIMIT 20 OFFSET 10',
            'limit_offset_comma',
        ),
        (
            'SELECT UTC_TIMESTAMP',
            "SELECT date_trunc('second', statement_timestamp() AT TIME ZONE 'UTC')",
            'utc_timestamp',
        ),
    ],
)
def test_a_token_rule_rewrites_its_construct(text: str, expected: str, rule: str) -> None:
    """Each rule's output, and the rule recorded."""
    translation = translate(text, PROFILE)
    assert translation.sql == expected
    assert rule in translation.rules


def test_two_minus_signs_are_kept_apart() -> None:
    """PostgreSQL would read ``--`` as a comment."""
    assert _sql('SELECT 5--1') == 'SELECT 5- -1'


def test_a_literal_mysql_reads_as_written_records_no_rule() -> None:
    """A literal whose text is already PostgreSQL's records no ``string_literals``."""
    assert 'string_literals' not in translate("SELECT 'it''s'", PROFILE).rules


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ("SELECT 1 FROM t WHERE code RLIKE '^a'", """SELECT 1 FROM "t" WHERE "code" ~* '^a'"""),
        (
            "SELECT 1 FROM t WHERE code NOT REGEXP '^a'",
            """SELECT 1 FROM "t" WHERE "code" !~* '^a'""",
        ),
    ],
)
def test_a_regular_expression_match_is_case_insensitive_and_flagged(
    text: str, expected: str
) -> None:
    """The dialects differ, and the translation says so."""
    translation = translate(text, PROFILE)
    assert (translation.sql, translation.flags) == (expected, (FLAG_REGEX,))


def test_the_execution_time_hint_is_removed_and_its_value_kept() -> None:
    """A hint that is not the first token still belongs to its SELECT."""
    translation = translate('SELECT /*+ MAX_EXECUTION_TIME(500) */ `t`.`id` FROM `t`', PROFILE)
    assert (translation.sql, translation.statement_timeout_ms, translation.removed_hints) == (
        'SELECT "t"."id" FROM "t"',
        500,
        ('/*+ MAX_EXECUTION_TIME(500) */',),
    )


def test_the_execution_time_hint_on_a_subquery_is_ignored() -> None:
    """MySQL honors it only on the statement's own SELECT."""
    translation = translate(
        'SELECT 1 FROM t WHERE id IN (SELECT /*+ MAX_EXECUTION_TIME(9) */ t_id FROM u)', PROFILE
    )
    assert (translation.statement_timeout_ms, translation.rules) == (
        None,
        ('max_execution_time_hint', 'quote_identifiers'),
    )


def test_a_hint_comment_where_mysql_ignores_it_is_a_comment() -> None:
    """Only straight after the opening keyword is ``/*+`` a hint."""
    translation = translate('SELECT 1 /*+ MAX_EXECUTION_TIME(9) */ FROM t', PROFILE)
    assert (translation.statement_timeout_ms, translation.rules) == (
        None,
        ('comments', 'quote_identifiers'),
    )


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        (
            'SELECT t.id FROM t IGNORE INDEX (ix_a, ix_b) WHERE t.id = 1',
            'SELECT "t"."id" FROM "t" WHERE "t"."id" = 1',
        ),
        (
            'SELECT t.id FROM t AS x FORCE INDEX FOR ORDER BY (ix) ORDER BY x.id',
            'SELECT "t"."id" FROM "t" AS "x" ORDER BY "x"."id"',
        ),
    ],
)
def test_an_index_hint_is_removed_and_recorded(text: str, expected: str) -> None:
    """It changes MySQL's plan, never the rows."""
    translation = translate(text, PROFILE)
    assert (translation.sql, 'index_hint' in translation.rules) == (expected, True)


@pytest.mark.parametrize(
    ('text', 'expected', 'rule'),
    [
        (
            'SELECT STRAIGHT_JOIN t.id FROM t, u WHERE u.t_id = t.id',
            'SELECT "t"."id" FROM "t", "u" WHERE "u"."t_id" = "t"."id"',
            'straight_join',
        ),
        (
            'SELECT t.id FROM t STRAIGHT_JOIN u ON u.t_id = t.id',
            'SELECT "t"."id" FROM "t" INNER JOIN "u" ON "u"."t_id" = "t"."id"',
            'straight_join',
        ),
        (
            'SELECT t.id FROM t STRAIGHT_JOIN u',
            'SELECT "t"."id" FROM "t" CROSS JOIN "u"',
            'straight_join',
        ),
        ('SELECT t.id FROM t JOIN u', 'SELECT "t"."id" FROM "t" CROSS JOIN "u"', 'join_condition'),
        (
            'SELECT t.id FROM t CROSS JOIN u ON u.t_id = t.id',
            'SELECT "t"."id" FROM "t" INNER JOIN "u" ON "u"."t_id" = "t"."id"',
            'join_condition',
        ),
    ],
)
def test_a_join_is_written_as_postgresql_reads_it(text: str, expected: str, rule: str) -> None:
    """STRAIGHT_JOIN is an inner join; a join's condition decides INNER or CROSS."""
    translation = translate(text, PROFILE)
    assert (translation.sql, rule in translation.rules) == (expected, True)


# ---------------------------------------------------------------------- sort keys


@pytest.mark.parametrize(
    ('order_by', 'expected'),
    [
        ('t.n', '"t"."n" NULLS FIRST'),
        ('t.n ASC', '"t"."n" ASC NULLS FIRST'),
        ('t.n DESC', '"t"."n" DESC NULLS LAST'),
        ('t.id DESC', '"t"."id" DESC'),
        ('t.code', '"t"."code"'),
        ('t.name', 'upper("t"."name") NULLS FIRST'),
        ('t.name DESC, t.id', 'upper("t"."name") DESC NULLS LAST, "t"."id"'),
        ('`t`.`order`', '"t"."order" NULLS FIRST'),
        ('x', 'upper("t"."name") NULLS FIRST'),
        ('2', 'upper("t"."name") NULLS FIRST'),
        ('1', '1'),
        ('note', '"note" NULLS FIRST'),
        (f'{SCHEMA}.t.n', f'"{SCHEMA}"."t"."n" NULLS FIRST'),
    ],
)
def test_a_sort_key_is_rewritten_by_its_columns_profile(order_by: str, expected: str) -> None:
    """NULLs sort where MySQL puts them; text sorts as MySQL's collation does."""
    sql = _sql(f'SELECT t.id, t.name AS x FROM t ORDER BY {order_by}')
    assert sql == f'SELECT "t"."id", "t"."name" AS "x" FROM "t" ORDER BY {expected}'


def test_a_key_whose_order_nothing_reproduces_is_flagged() -> None:
    """The key is left as it is, and the rows may come back in another order."""
    translation = translate('SELECT t.note FROM t ORDER BY t.note', PROFILE)
    assert (translation.sql, translation.flags) == (
        'SELECT "t"."note" FROM "t" ORDER BY "t"."note" NULLS FIRST',
        (FLAG_ORDER,),
    )


def test_a_key_on_a_column_the_profile_could_not_measure_is_flagged() -> None:
    """Nothing says byte order is MySQL's, so the order may differ."""
    translation = translate('SELECT t.blank FROM t ORDER BY t.blank', PROFILE)
    assert (translation.sql, translation.flags, 'text_sort_unmeasured' in translation.rules) == (
        'SELECT "t"."blank" FROM "t" ORDER BY "t"."blank" NULLS FIRST',
        (FLAG_ORDER,),
        True,
    )


def test_a_key_on_an_enum_is_left_and_not_flagged() -> None:
    """Both servers sort an enum by member position, declared in MySQL's order."""
    translation = translate('SELECT t.state FROM t ORDER BY t.state DESC', PROFILE)
    assert (translation.sql, translation.flags) == (
        'SELECT "t"."state" FROM "t" ORDER BY "t"."state" DESC NULLS LAST',
        (),
    )


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('SELECT t.id AS N FROM t ORDER BY n', 'SELECT "t"."id" AS "N" FROM "t" ORDER BY "N"'),
        (
            'SELECT t.code FROM t ORDER BY CODE DESC',
            'SELECT "t"."code" FROM "t" ORDER BY "code" DESC',
        ),
        (
            'SELECT t.n AS Big FROM t ORDER BY BIG',
            'SELECT "t"."n" AS "Big" FROM "t" ORDER BY "Big" NULLS FIRST',
        ),
    ],
)
def test_a_key_naming_an_item_in_another_case_is_written_as_the_item_names_it(
    text: str, expected: str
) -> None:
    """MySQL matches the name without regard to case; PostgreSQL matches a quoted name exactly."""
    translation = translate(text, PROFILE)
    assert (translation.sql, 'sort_key_alias_case' in translation.rules) == (expected, True)


def test_an_upper_key_naming_an_item_in_another_case_sorts_by_its_expression() -> None:
    """The item's expression replaces the name inside ``upper()``."""
    translation = translate('SELECT t.name AS X FROM t ORDER BY x', PROFILE)
    assert (translation.sql, 'sort_key_alias_case' in translation.rules) == (
        'SELECT "t"."name" AS "X" FROM "t" ORDER BY upper("t"."name") NULLS FIRST',
        False,
    )


def test_a_key_through_a_derived_table_takes_its_base_columns_profile() -> None:
    """The derived table's output name leads to the column it selects."""
    sql = _sql(
        'SELECT d.nm FROM (SELECT t.name AS nm, t.id FROM t) AS d '
        'INNER JOIN u ON u.t_id = d.id ORDER BY d.nm, d.id'
    )
    assert sql.endswith('ORDER BY upper("d"."nm") NULLS FIRST, "d"."id"')


def test_an_outer_join_makes_a_not_null_column_nullable() -> None:
    """The right side of a LEFT JOIN, and the left side of a RIGHT JOIN, can be NULL."""
    left = _sql('SELECT t.id FROM t LEFT JOIN u ON u.t_id = t.id ORDER BY u.id, t.id')
    right = _sql('SELECT t.id FROM t RIGHT JOIN u ON u.t_id = t.id ORDER BY u.id, t.id')
    assert (left[left.index('ORDER') :], right[right.index('ORDER') :]) == (
        'ORDER BY "u"."id" NULLS FIRST, "t"."id"',
        'ORDER BY "u"."id", "t"."id" NULLS FIRST',
    )


def test_a_window_inside_a_subquery_is_rewritten() -> None:
    """Every ORDER BY is found, whatever block or window holds it."""
    sql = _sql(
        'SELECT d.r FROM (SELECT ROW_NUMBER() OVER (PARTITION BY t.code ORDER BY t.n DESC, '
        't.name ROWS UNBOUNDED PRECEDING) AS r FROM t) AS d ORDER BY d.r'
    )
    assert sql == (
        'SELECT "d"."r" FROM (SELECT ROW_NUMBER() OVER (PARTITION BY "t"."code" ORDER BY '
        '"t"."n" DESC NULLS LAST, upper("t"."name") NULLS FIRST ROWS UNBOUNDED PRECEDING) AS "r" '
        'FROM "t") AS "d" ORDER BY "d"."r"'
    )


@pytest.mark.parametrize(('key', 'expected'), [('t.n', '"t"."n"'), ('n', '"n"')])
def test_a_subquery_key_resolves_against_its_enclosing_block(key: str, expected: str) -> None:
    """A correlated key, qualified or not, names a column of an outer source."""
    sql = _sql(
        f'SELECT t.id FROM t WHERE EXISTS (SELECT 1 FROM u WHERE u.t_id = t.id ORDER BY {key})'
    )
    assert sql.endswith(f'ORDER BY {expected} NULLS FIRST)')


def test_an_unqualified_key_finds_a_derived_tables_column() -> None:
    """The one source with an item of that name owns it."""
    assert _sql('SELECT 1 FROM (SELECT t.name AS nm FROM t) AS d ORDER BY nm') == (
        'SELECT 1 FROM (SELECT "t"."name" AS "nm" FROM "t") AS "d" ORDER BY upper("nm") NULLS FIRST'
    )


def test_an_implicit_alias_names_its_item() -> None:
    """``COUNT(*) c`` is the item ``c``, a count, so its key needs no clause."""
    assert _sql('SELECT ALL COUNT(*) c FROM t ORDER BY c') == (
        'SELECT ALL COUNT(*) "c" FROM "t" ORDER BY "c"'
    )


def test_a_write_rewrites_the_keys_of_its_subqueries() -> None:
    """An UPDATE's subquery sorts as a SELECT's does; the table's alias is in scope."""
    assert _sql(
        'UPDATE t AS x SET n = (SELECT u.id FROM u WHERE u.t_id = x.id ORDER BY u.label LIMIT 1) '
        'WHERE x.id = 1'
    ) == (
        'UPDATE "t" AS "x" SET "n" = (SELECT "u"."id" FROM "u" WHERE "u"."t_id" = "x"."id" '
        'ORDER BY upper("u"."label") LIMIT 1) WHERE "x"."id" = 1'
    )


def test_a_distinct_with_an_upper_key_becomes_a_group_by() -> None:
    """PostgreSQL wants a DISTINCT's sort keys in its select list; GROUP BY does not."""
    translation = translate(
        "SELECT /*+ MAX_EXECUTION_TIME(9) */ DISTINCT t.name FROM t WHERE t.name LIKE '%a%' "
        'ORDER BY t.name LIMIT 5',
        PROFILE,
    )
    assert (translation.sql, 'distinct_as_group_by' in translation.rules) == (
        """SELECT "t"."name" FROM "t" WHERE upper("t"."name") LIKE upper('%a%') GROUP BY 1 """
        'ORDER BY upper("t"."name") NULLS FIRST LIMIT 5',
        True,
    )


def test_a_distinct_with_two_upper_keys_groups_once() -> None:
    """Every item is grouped by its ordinal, once."""
    assert _sql('SELECT DISTINCT t.name, u.label FROM t, u ORDER BY t.name, u.label') == (
        'SELECT "t"."name", "u"."label" FROM "t", "u" GROUP BY 1, 2 '
        'ORDER BY upper("t"."name") NULLS FIRST, upper("u"."label")'
    )


def test_a_distinct_whose_keys_need_no_upper_keeps_distinct() -> None:
    """Only an ``upper()`` key needs the rewrite."""
    assert _sql('SELECT DISTINCT t.code FROM t ORDER BY t.code') == (
        'SELECT DISTINCT "t"."code" FROM "t" ORDER BY "t"."code"'
    )


@pytest.mark.parametrize(
    ('key', 'expected'),
    [
        ('COUNT(*) DESC', 'COUNT(*) DESC'),
        ('c', '"c"'),
        ('MAX(t.n)', 'MAX("t"."n") NULLS FIRST'),
        ('MIN(t.code) DESC', 'MIN("t"."code") DESC NULLS LAST'),
        ('7 - 2', '7 - 2 NULLS FIRST'),
    ],
)
def test_an_aggregate_or_constant_key_takes_what_it_computes(key: str, expected: str) -> None:
    """A count is a number and never NULL; MIN and MAX can be NULL; a constant names no
    column and keeps the NULL order clause."""
    sql = _sql(f'SELECT t.code, COUNT(*) AS c FROM t GROUP BY t.code ORDER BY {key}')
    assert sql == (
        f'SELECT "t"."code", COUNT(*) AS "c" FROM "t" GROUP BY "t"."code" ORDER BY {expected}'
    )


@pytest.mark.parametrize(
    ('text', 'reason', 'detail'),
    [
        ('SELECT t.id FROM t ORDER BY t.n + 1', 'sort_key_expression', '"t"."n" + 1'),
        ('SELECT t.n + 1 AS m FROM t ORDER BY m', 'sort_key_expression', '"t"."n" + 1'),
        ('SELECT t.id FROM t ORDER BY MIN(t.name)', 'sort_key_expression', 'MIN("t"."name")'),
        ('SELECT t.id FROM t ORDER BY COUNT(t.n) + 1', 'sort_key_expression', 'COUNT("t"."n") + 1'),
        ('SELECT 1 FROM v ORDER BY id', 'sort_key_unknown_column', 'v.id'),
        (
            'SELECT t.id FROM t ORDER BY COALESCE(t.n, 0)',
            'sort_key_expression',
            'COALESCE("t"."n", 0)',
        ),
        ('SELECT t.id FROM t ORDER BY z.n', 'sort_key_unresolved', 'z.n'),
        ('SELECT t.id FROM t ORDER BY 3', 'sort_key_unresolved', '3'),
        ('SELECT * FROM t ORDER BY 1', 'sort_key_ordinal_star', '1'),
        ('SELECT t.id, t.* FROM t ORDER BY 1', 'sort_key_ordinal_star', '1'),
        ('SELECT d.q FROM (SELECT t.id FROM t) AS d ORDER BY d.q', 'sort_key_unresolved', 'd.q'),
        ('SELECT 1 FROM t, u ORDER BY id', 'sort_key_ambiguous', 'id'),
        ('SELECT t.id AS k, t.n AS k FROM t ORDER BY k', 'sort_key_ambiguous', 'k'),
        ('SELECT t.id FROM t ORDER BY t.missing', 'sort_key_unknown_column', 't.missing'),
        ('SELECT v.id FROM v ORDER BY v.id', 'sort_key_unknown_column', 'v.id'),
        ('SELECT v.id FROM v ORDER BY id', 'sort_key_unknown_column', 'v.id'),
        (
            'SELECT DISTINCT t.name FROM t GROUP BY t.name ORDER BY t.name',
            'distinct_sort_key',
            None,
        ),
        ('SELECT DISTINCT COUNT(*), t.name FROM t ORDER BY t.name', 'distinct_sort_key', None),
    ],
)
def test_a_sort_key_that_cannot_be_resolved_is_refused(
    text: str, reason: str, detail: str | None
) -> None:
    """A key is resolved to a profiled column or refused by name, never guessed."""
    translation = translate(text, PROFILE)
    assert (translation.outcome, translation.reason, translation.detail) == (
        Outcome.REFUSED,
        reason,
        detail,
    )


@pytest.mark.parametrize(
    ('text', 'reason', 'detail'),
    [
        ('SELECT 1 FROM t WHERE t.state < "b"', 'enum_order_comparison', 't.state'),
        ('SELECT 1 FROM t WHERE "b" >= state', 'enum_order_comparison', 'state'),
        ('SELECT 1 FROM t WHERE state NOT BETWEEN "a" AND "b"', 'enum_order_comparison', 'state'),
        (
            'SELECT 1 FROM t WHERE "b" BETWEEN t.code AND t.state',
            'enum_order_comparison',
            't.state',
        ),
        ('SELECT 1 FROM t WHERE COALESCE(t.state, "a") > "b"', 'enum_order_comparison', 't.state'),
        (
            'SELECT 1 FROM t WHERE (SELECT x.state FROM t AS x LIMIT 1) <= "b"',
            'enum_order_comparison',
            'x.state',
        ),
        ('DELETE FROM t WHERE state > "a"', 'enum_order_comparison', 'state'),
        ('SELECT MAX(t.state) FROM t', 'enum_min_max', 't.state'),
        ('SELECT t.id, MIN(state) OVER (PARTITION BY t.id) FROM t', 'enum_min_max', 'state'),
        ('SELECT t.id FROM t ORDER BY MAX(t.state)', 'enum_min_max', 't.state'),
    ],
)
def test_an_enum_compared_or_aggregated_by_order_is_refused(
    text: str, reason: str, detail: str
) -> None:
    """MySQL uses the enum's string there, PostgreSQL its member position."""
    translation = translate(text, PROFILE)
    assert (translation.outcome, translation.reason, translation.detail) == (
        Outcome.REFUSED,
        reason,
        detail,
    )


@pytest.mark.parametrize(
    'condition',
    [
        "t.state = 'a'",
        "t.state IN ('a', 'b')",
        't.state IS NULL',
        "t.n > (SELECT MIN(x.id) FROM t AS x WHERE x.state = 'a')",
        "t.code > 'a'",
    ],
)
def test_an_enum_compared_by_equality_is_translated(condition: str) -> None:
    """Equality and membership mean the same on both servers; a subquery's WHERE gives no value."""
    assert translate(f'SELECT 1 FROM t WHERE {condition}', PROFILE).outcome is Outcome.TRANSLATED


@pytest.mark.parametrize(
    ('condition', 'expected'),
    [
        ("t.name LIKE 'a%'", """upper("t"."name") LIKE upper('a%')"""),
        ("name NOT LIKE '%b'", """upper("name") NOT LIKE upper('%b')"""),
        (
            "t.name LIKE 'co\\\\_x%'",
            r"""upper("t"."name") LIKE upper('co\_x%')""",
        ),
        (
            "t.name LIKE 'a!%%' ESCAPE '!'",
            """upper("t"."name") LIKE upper('a!%%') ESCAPE upper('!')""",
        ),
        ('t.name LIKE u.label', 'upper("t"."name") LIKE upper("u"."label")'),
    ],
)
def test_like_on_an_upper_column_compares_upper_cased_text(condition: str, expected: str) -> None:
    """The copy's ``upper()`` index can serve it; escapes keep their meaning."""
    translation = translate(f'SELECT 1 FROM t, u WHERE {condition}', PROFILE)
    assert translation.sql == f'SELECT 1 FROM "t", "u" WHERE {expected}'
    assert 'like_upper' in translation.rules


@pytest.mark.parametrize(
    'column',
    ['t.code', 't.note', 't.blank', 't.missing', "'x'", 'UPPER(t.name)'],
    ids=['bytes', 'differs', 'unmeasured', 'unresolved', 'literal', 'expression'],
)
def test_like_on_anything_else_becomes_ilike(column: str) -> None:
    """Only a column of class ``upper`` is compared upper-cased."""
    translation = translate(f"SELECT 1 FROM t WHERE {column} LIKE 'a%'", PROFILE)
    assert translation.sql is not None
    assert translation.sql.endswith(" ILIKE 'a%'")
    assert 'like_upper' not in translation.rules


def test_an_empty_profile_refuses_every_column_key() -> None:
    """With no tables listed, no column is known to be text or not."""
    assert translate('SELECT t.id FROM t ORDER BY t.id', EMPTY_PROFILE).reason == (
        'sort_key_unknown_column'
    )


# ----------------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    ('text', 'reason', 'detail'),
    [
        ('REPLACE INTO t (id) VALUES (1)', 'replace_into', None),
        ('REPLACE INTO t (id) SELECT 1', 'replace_into', None),
        ('CREATE TABLE x AS SELECT 1', 'create_table_select', None),
        ("SELECT JSON_EXTRACT(t.code, '$[0]') FROM t", 'json_extract', 'JSON_EXTRACT'),
        ("SELECT t.code->'$[0]' FROM t", 'json_operator', '->'),
        ('SELECT IFNULL(t.n, 0) FROM t', 'unknown_function', 'IFNULL'),
        ('SELECT NOW()', 'time_function', 'NOW'),
        ('SELECT t.n DIV 2 FROM t', 'mysql_keyword', 'DIV'),
        ('SELECT t.n / 2 FROM t', 'division', '/'),
        ('SELECT 1 FROM t WHERE t.n = 1 || t.n = 2', 'mysql_operator', '||'),
        ('SELECT @x', 'user_variable', '@x'),
        ('UPDATE t SET n = @@max_connections', 'system_variable', '@@max_connections'),
        ('SELECT 1 UNION SELECT 2', 'set_operation', 'UNION'),
        ('WITH c AS (SELECT 1) SELECT * FROM c', 'unsupported_construct', 'WITH'),
        ('SELECT /*+ JOIN_ORDER(t, u) */ 1 FROM t', 'optimizer_hint', 'JOIN_ORDER'),
        ('SELECT /*+ MAX_EXECUTION_TIME(x) */ 1 FROM t', 'optimizer_hint', 'MAX_EXECUTION_TIME'),
        ('SELECT 1 FROM t USE KEY', 'mysql_keyword', 'USE'),
        ('INSERT IGNORE INTO t (id) VALUES (1)', 'mysql_keyword', 'IGNORE'),
        (
            'INSERT INTO t (id) VALUES (1) ON DUPLICATE KEY UPDATE id = 2',
            'mysql_keyword',
            'DUPLICATE',
        ),
        ('INSERT t (id) VALUES (1)', 'insert_without_into', None),
        ('SELECT IFNULL (t.n, 0) FROM t', 'unknown_function', 'IFNULL'),
        ('INSERT INTO t SET id = 1', 'unsupported_statement', 'INSERT without VALUES or SELECT'),
        ('SELECT 1 FROM other.t', 'foreign_schema', 'other'),
        ('SELECT other.t.id FROM t', 'foreign_schema', 'other'),
        ('SELECT 1 FROM (t JOIN u ON u.t_id = t.id)', 'parenthesized_join', None),
        ('SELECT 1 FROM t; SELECT 2', 'multiple_statements', None),
        ("SELECT 'a' 'b'", 'adjacent_string_literals', None),
        (r"SELECT 'a\0'", 'nul_in_string', None),
        ('SELECT UTC_TIMESTAMP(3)', 'utc_timestamp_precision', None),
        ('SELECT t.id INTO @x FROM t', 'user_variable', '@x'),
        ('SELECT t.id FROM t INTO OUTFILE', 'mysql_keyword', 'OUTFILE'),
        ('SELECT t.id INTO q FROM t', 'select_into', None),
        ('UPDATE t, u SET t.n = 1', 'multi_table_write', None),
        ('UPDATE t JOIN u ON u.t_id = t.id SET n = 1', 'multi_table_write', None),
        ('DELETE t FROM t', 'multi_table_write', None),
        ('DELETE FROM t USING t, u', 'multi_table_write', None),
        ('DELETE FROM t WHERE n = 1 LIMIT 5', 'write_order_or_limit', None),
        ('UPDATE t SET n = 1 ORDER BY id', 'write_order_or_limit', None),
        ('UPDATE t SET t.n = 1', 'qualified_set_column', None),
        ('UPDATE t SET n = 1, id = n + 1', 'update_assignment_order', 'n'),
        ('UPDATE t n = 1', 'unsupported_statement', 'UPDATE without SET'),
        ('SELECT 1 FROM t ORDER t.id', 'unsupported_statement', 'ORDER without BY'),
        ('SELECT 1 FROM (SELECT 1)', 'unsupported_statement', 'a derived table without an alias'),
        ('SELECT 1, FROM t', 'unsupported_statement', 'an empty list item'),
        ('SELECT 1 FROM 5', 'unsupported_statement', 'a table name expected'),
        ('SELECT 1 FROM t LEFT u', 'unsupported_statement', 'FROM at LEFT'),
        ('SELECT 1 FROM t LIMIT 5,', 'unsupported_statement', 'LIMIT offset without a count'),
        ('SELECT (1', 'lex_error', 'unbalanced parentheses'),
        ('SELECT 1)', 'lex_error', 'unbalanced parentheses'),
        ('TABLE t', 'unsupported_statement', 'TABLE'),
        ('INSERT INTO t (id + 1) VALUES (1)', 'unsupported_statement', 'an INSERT column list'),
    ],
)
def test_a_construct_no_rule_covers_is_refused_by_name(
    text: str, reason: str, detail: str | None
) -> None:
    """Refused, never passed through; every reason is a registered one."""
    translation = translate(text, PROFILE)
    assert (translation.outcome, translation.reason, translation.detail) == (
        Outcome.REFUSED,
        reason,
        detail,
    )


def test_every_refusal_reason_is_registered() -> None:
    """An unregistered reason cannot be raised."""
    with pytest.raises(AssertionError, match='not_a_reason'):
        RefusedError('not_a_reason')


def test_the_profiles_own_schema_may_qualify_a_table() -> None:
    """The PostgreSQL schema has the MySQL schema's name."""
    assert _sql(f'SELECT 1 FROM {SCHEMA}.t') == f'SELECT 1 FROM "{SCHEMA}"."t"'


# ------------------------------------------------------------------------ capture


def _schema_profile(ascii_order: str) -> TextProfile:
    """Return a profile of every table the import defines, from its table schemas.

    Every ASCII text column gets ``ascii_order``, every other text column ``differs``,
    every enum ``enum`` and every other column ``not_text``: the classes the copy's
    profile writer gives, with the ASCII columns in the class under test.
    """
    tables: dict[str, dict[str, dict[str, object]]] = {}
    for path in sorted(TABLE_SCHEMAS.glob('*.json')):
        columns = tables.setdefault(path.stem, {})
        for entry in json.loads(path.read_text(encoding='utf-8')):
            if 'field_name' not in entry:
                continue
            kind = str(entry['field_type'])
            text = kind.startswith('varchar') or kind == 'text'
            ascii_text = 'field_charset' in entry and entry['field_charset'] == 'ascii'
            order = 'not_text'
            if kind == 'enum':
                order = 'enum'
            elif text:
                order = ascii_order if ascii_text else 'differs'
            nullable = not ('field_notnull' in entry and entry['field_notnull'] is True)
            columns[entry['field_name']] = {'order': order, 'nullable': nullable}
    return TextProfile.from_json(json.dumps({'schema': SCHEMA, 'tables': tables}))


def _capture_translations(profile: TextProfile) -> list[Translation]:
    """Translate every statement of the committed capture."""
    return [
        translate(statement.text, profile)
        for block in query_capture.read_capture(CAPTURE)
        for statement in block.statements
    ]


@pytest.mark.parametrize('ascii_order', ['bytes', 'upper', 'unmeasured'])
def test_no_statement_of_the_committed_capture_is_refused(ascii_order: str) -> None:
    """Under a profile of the kind the copy writes, each statement is translated, with its
    rules registered and a build's ``SELECT``, or not replayed with its class as reason."""
    unhandled = []
    for translation in _capture_translations(_schema_profile(ascii_order)):
        if translation.outcome is Outcome.TRANSLATED:
            handled = translation.sql is not None and set(translation.rules) <= set(RULES)
            if translation.statement_class is StatementClass.WRITE_SELECT:
                handled = handled and translation.select is not None
        elif translation.outcome is Outcome.NOT_REPLAYED:
            handled = translation.reason == translation.statement_class.value
        else:
            handled = False
        if not handled:
            unhandled.append(translation)
    assert unhandled == []


# ------------------------------------------------------------------------- report


def test_counts_tally_classes_rules_flags_and_refusals() -> None:
    """Each kind of count, and its rendering."""
    translations = [
        translate(text, PROFILE)
        for text in (
            'commit',
            'SELECT t.note FROM t ORDER BY t.note',
            'SELECT NOW()',
            'SELECT IFNULL(1, 2)',
        )
    ]
    counts = count(translations)
    assert format_counts('title', counts) == '\n'.join(
        [
            'title',
            '  statements: 4',
            '  class / outcome:',
            '         2  read / refused',
            '         1  read / translated',
            '         1  transaction_control / not_replayed',
            '  rules:',
            '         1  nulls_order',
            '         1  quote_identifiers',
            '         1  text_sort_differs',
            '  flags:',
            '         1  order_may_differ',
            '  refusals:',
            '         1  time_function',
            '         1    NOW',
            '         1  unknown_function',
            '         1    IFNULL',
        ]
    )


def _write_inputs(tmp_path: Path) -> tuple[Path, Path]:
    """Write a two-statement capture and the test profile; return their paths."""
    capture = tmp_path / 'queries.sql'
    query_capture.write_capture(
        capture,
        [
            query_capture.Block(
                tag='s/r',
                url='/u',
                statements=[
                    query_capture.Statement(connection=1, text='SELECT t.id FROM t'),
                    query_capture.Statement(connection=1, text='SELECT NOW()'),
                ],
            )
        ],
    )
    profile = tmp_path / 'profile.json'
    profile.write_text(json.dumps(PROFILE_JSON), encoding='utf-8')
    return capture, profile


def test_the_command_prints_refused_statements_and_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--show refused`` prints each refused statement before the counts."""
    capture, profile = _write_inputs(tmp_path)
    assert main([str(capture), '--profile', str(profile), '--show', 'refused']) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:3] == ['-- s/r #1 read refused time_function NOW', 'SELECT NOW()', str(capture)]


def test_the_module_runs_as_a_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``python -m benchmarks.pg_dialect --show all`` prints every statement translated."""
    capture, profile = _write_inputs(tmp_path)
    monkeypatch.setattr(
        sys, 'argv', ['pg_dialect', str(capture), '--profile', str(profile), '--show', 'all']
    )
    with pytest.raises(SystemExit) as stopped:
        runpy.run_module('benchmarks.pg_dialect', run_name='__main__')
    assert stopped.value.code == 0
    assert capsys.readouterr().out.splitlines()[:2] == [
        '-- s/r #0 read translated quote_identifiers',
        'SELECT "t"."id" FROM "t"',
    ]
