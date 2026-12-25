"""The operands an enum rule reads whole, an enum against a number, and a write's hinted SELECT."""

import pytest

from benchmarks.pg_dialect import Outcome, translate
from tests.benchmarks.test_pg_dialect import PROFILE


@pytest.mark.parametrize(
    ('text', 'reason', 'detail'),
    [
        (
            "SELECT 1 FROM t WHERE CASE WHEN t.id = 1 THEN t.state ELSE t.state END > 'a'",
            'enum_order_comparison',
            't.state',
        ),
        (
            "SELECT 1 FROM t WHERE 'a' < CASE t.id WHEN 1 THEN t.code ELSE t.state END",
            'enum_order_comparison',
            't.state',
        ),
        (
            'SELECT 1 FROM t WHERE CASE WHEN t.id = 1 THEN CASE WHEN t.n = 2 THEN t.state END '
            "END >= 'a'",
            'enum_order_comparison',
            't.state',
        ),
        ("SELECT 'a' < ANY (SELECT state FROM t)", 'enum_order_comparison', 'state'),
        (
            "SELECT 1 FROM t WHERE 'a' < SOME (SELECT x.state FROM t AS x)",
            'enum_order_comparison',
            'x.state',
        ),
        (
            "SELECT 1 FROM t WHERE 'a' >= ALL (SELECT x.state FROM t AS x)",
            'enum_order_comparison',
            'x.state',
        ),
        ('SELECT 1 FROM t WHERE t.state = 1', 'enum_number_comparison', 't.state'),
        ('SELECT 1 FROM t WHERE 2 <> state', 'enum_number_comparison', 'state'),
        ('SELECT 1 FROM t WHERE t.state != -1', 'enum_number_comparison', 't.state'),
        (
            'SELECT 1 FROM t WHERE COALESCE(t.state, "a") = 1.5',
            'enum_number_comparison',
            't.state',
        ),
        ('UPDATE t SET n = 1 WHERE state = 3', 'enum_number_comparison', 'state'),
        ('UPDATE t SET state = 1 WHERE t.id = 2', 'enum_number_comparison', 'state'),
    ],
)
def test_an_enum_in_an_operand_read_whole_or_against_a_number_is_refused(
    text: str, reason: str, detail: str
) -> None:
    """A ``CASE`` and a quantified subquery are read whole, as a parenthesized operand is.

    Against a number MySQL compares an enum by its member index, and PostgreSQL has no
    operator for it.
    """
    translation = translate(text, PROFILE)
    assert (translation.outcome, translation.reason, translation.detail) == (
        Outcome.REFUSED,
        reason,
        detail,
    )


@pytest.mark.parametrize(
    'condition',
    [
        "t.n = 1 AND t.state = 'a'",
        't.id < ANY (SELECT x.id FROM t AS x)',
        't.n >= ALL (SELECT x.n FROM t AS x)',
        'CASE WHEN t.id = 1 THEN t.n ELSE 2 END > 1',
        "1 < CASE t.code WHEN 'a' THEN t.n ELSE 2 END",
    ],
)
def test_an_operand_without_an_enum_is_translated(condition: str) -> None:
    """Numbers, quantified subqueries and ``CASE`` keep working where no enum is read."""
    assert translate(f'SELECT 1 FROM t WHERE {condition}', PROFILE).outcome is Outcome.TRANSLATED


@pytest.mark.parametrize(
    'text',
    [
        'INSERT INTO t (id) SELECT /*+ MAX_EXECUTION_TIME(500) */ u.id FROM u',
        'INSERT INTO t SELECT /*+ MAX_EXECUTION_TIME(500) */ u.id, u.t_id FROM u',
    ],
)
def test_the_execution_time_hint_on_a_writes_own_select_is_refused(text: str) -> None:
    """MySQL would honor it on that SELECT timed alone and not on the write."""
    translation = translate(text, PROFILE)
    assert (translation.outcome, translation.reason) == (Outcome.REFUSED, 'write_select_hint')


def test_a_hinted_select_after_with_keeps_its_own_refusal() -> None:
    """A statement that starts with ``WITH`` is no write, and is refused as what it is."""
    translation = translate(
        'WITH c AS (SELECT u.id FROM u) SELECT /*+ MAX_EXECUTION_TIME(500) */ c.id FROM c',
        PROFILE,
    )
    assert (translation.outcome, translation.reason) == (
        Outcome.REFUSED,
        'unsupported_construct',
    )


def test_the_execution_time_hint_on_a_writes_subquery_is_ignored() -> None:
    """MySQL honors it neither on the write nor on its SELECT timed alone."""
    translation = translate(
        'INSERT INTO t (id) SELECT u.id FROM u '
        'WHERE u.id IN (SELECT /*+ MAX_EXECUTION_TIME(9) */ x.t_id FROM u AS x)',
        PROFILE,
    )
    assert (translation.outcome, translation.statement_timeout_ms) == (Outcome.TRANSLATED, None)
