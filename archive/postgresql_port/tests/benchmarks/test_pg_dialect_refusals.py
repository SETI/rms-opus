"""What the translator refuses rather than translate into a statement that answers otherwise."""

import json
from collections import Counter

import pytest

from benchmarks.pg_dialect import Outcome, TextProfile, translate
from tests.benchmarks.test_pg_dialect import PROFILE, _capture_translations, _schema_profile


@pytest.mark.parametrize('escape', ['a', 'Z'])
def test_like_escaped_by_a_letter_is_refused(escape: str) -> None:
    """``upper()`` would make the escape the pattern's own upper-cased letter."""
    translation = translate(f"SELECT 1 FROM t WHERE t.name LIKE 'A%' ESCAPE '{escape}'", PROFILE)
    assert (translation.outcome, translation.reason, translation.detail) == (
        Outcome.REFUSED,
        'like_escape_letter',
        f"'{escape}'",
    )


def test_an_enum_compared_through_a_derived_expression_is_refused() -> None:
    """Whether the derived column is the enum is not followed, so its order is not trusted."""
    translation = translate(
        "SELECT 1 FROM (SELECT COALESCE(t.state, 'a') AS state FROM t) AS d WHERE d.state > 'a'",
        PROFILE,
    )
    assert (translation.outcome, translation.reason, translation.detail) == (
        Outcome.REFUSED,
        'enum_order_unresolved',
        'd.state',
    )


@pytest.mark.parametrize('order', [[], {}, 1, None])
def test_a_profile_order_that_is_not_a_name_is_rejected(order: object) -> None:
    """The message names the column, as for an unknown order's name."""
    data = {'schema': 's', 'tables': {'t': {'c': {'order': order, 'nullable': True}}}}
    with pytest.raises(ValueError, match=r'bad entry for t\.c'):
        TextProfile.from_json(json.dumps(data))


@pytest.mark.parametrize('ascii_order', ['bytes', 'upper', 'unmeasured'])
def test_the_committed_capture_leaves_out_only_session_and_transaction_statements(
    ascii_order: str,
) -> None:
    """No read of the committed capture is left out under another class's name."""
    reasons = Counter(
        translation.reason
        for translation in _capture_translations(_schema_profile(ascii_order))
        if translation.outcome is Outcome.NOT_REPLAYED
    )
    assert set(reasons) == {'session_state', 'transaction_control', 'not_recorded'}
