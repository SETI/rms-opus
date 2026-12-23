"""Taking a schema's own qualification out of a definition, and nothing else."""

import pytest

from benchmarks.pg_compare._sql_text import unqualified


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('CREATE INDEX i ON a.t USING btree (c)', 'CREATE INDEX i ON t USING btree (c)'),
        ('a.f(a.t.c, 1)', 'f(t.c, 1)'),
        ('x::a.item__state', 'x::item__state'),
        ("'a.value'::text", "'a.value'::text"),
        ("nextval('a.seq'::regclass)", "nextval('a.seq'::regclass)"),
        ("'it''s a.value' || a.t", "'it''s a.value' || t"),
        ("E'\\' a.value' || a.t", "E'\\' a.value' || t"),
        ("e'\\\\' || a.t", "e'\\\\' || t"),
        ('"a.b" + a.t', '"a.b" + t'),
        ('"a".t', '"a".t'),
        ('$body$ SELECT a.t $body$ || a.t', '$body$ SELECT a.t $body$ || t'),
        ('$$ a.t $$', '$$ a.t $$'),
        ('$1 + a.t', '$1 + t'),
        ('ba.t + a_b.t + a$.t', 'ba.t + a_b.t + a$.t'),
        ('1.5 + a.t', '1.5 + t'),
        ('a', 'a'),
        ("'unclosed a.t", "'unclosed a.t"),
    ],
)
def test_only_the_schemas_own_qualification_is_taken_out(text: str, expected: str) -> None:
    """Literals, quoted identifiers, dollar-quoted bodies and longer words are kept."""
    assert unqualified(text, 'a') == expected


def test_a_quoted_schema_name_is_taken_out_as_a_quoted_identifier() -> None:
    """A schema whose name ``quote_ident`` quotes loses its quoted qualification alone."""
    quoted = '"My ""Schema"""'
    other = '"My ""Schema"" too"'
    literal = f"'{quoted}.v'"
    text = f'{quoted}.t + {other}.u + {literal}'
    assert unqualified(text, quoted) == f't + {other}.u + {literal}'


def test_a_literal_naming_two_schemas_reads_apart_and_one_reads_alike() -> None:
    """A literal holding schema ``a``'s name and a dot reads apart from another literal,
    and alike when both schemas hold the same literal."""
    assert unqualified("DEFAULT 'a.marker'", 'a') != unqualified("DEFAULT 'b.marker'", 'b')
    assert unqualified("DEFAULT 'a.marker'", 'a') == unqualified("DEFAULT 'a.marker'", 'b')
