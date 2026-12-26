"""How captured statements are written, classified, and summarized."""

import json
from pathlib import Path

import pytest

from benchmarks import query_capture
from benchmarks.query_capture import Block, Statement

ANALYZE_TREE = """\
-> Limit: 100 row(s)  (cost=10.5 rows=100) (actual time=0.512..3.250 rows=100 loops=1)
    -> Nested loop inner join  (cost=10.5 rows=100) (actual time=0.5..3.2 rows=100 loops=1)
        -> Table scan on cache_12  (cost=1.1 rows=100) (actual time=0.1..0.3 rows=100 loops=1)
        -> Single-row index lookup on obs_general using PRIMARY (id=cache_12.id)  (cost=0.25 rows=1) (actual time=0.02..0.02 rows=1 loops=100)
"""


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('SELECT * FROM obs_general', 'read'),
        ('  select 1', 'read'),
        ('WITH t AS (SELECT 1) SELECT * FROM t', 'read'),
        ('SET SESSION sql_auto_is_null = 0', 'execute'),
        (
            'CREATE TEMPORARY TABLE temp_1 AS SELECT id FROM cache_1 LIMIT 10',
            'create_temporary_select',
        ),
        ('CREATE TEMPORARY TABLE temp_1 (id INT)', 'execute'),
        ('DROP TEMPORARY TABLE temp_1', 'execute'),
        ('INSERT INTO cache_1 (id) SELECT id FROM obs_general', 'write_select'),
        ('CREATE TABLE cache_1 AS SELECT id FROM obs_general', 'write_select'),
        ("INSERT INTO user_searches (selections_json) VALUES ('{}')", 'write'),
        (
            'INSERT INTO user_searches (selections_json) VALUES '
            r"""('{\"obs_general.target_name\": [\"select with\"]}')""",
            'write',
        ),
        ('INSERT INTO `select` (`with`) VALUES ("it\'s a ""select""")', 'write'),
        ("UPDATE django_session SET expire_date = NOW() WHERE session_key = 'x'", 'write'),
        ('CREATE TABLE cache_1 (id INT)', 'record'),
        ('DROP TABLE cache_1', 'record'),
        ('SHOW FULL TABLES', 'record'),
        ('COMMIT', 'skip'),
        ('START TRANSACTION', 'skip'),
    ],
)
def test_each_statement_is_replayed_by_its_shape(text: str, expected: str) -> None:
    """Reads are planned, connection state is executed, and other writes never run."""
    assert query_capture.classify(text) == expected


def test_a_write_is_planned_by_its_select() -> None:
    """The plan of an INSERT ... SELECT is the plan of the SELECT it reads."""
    text = 'INSERT INTO cache_1 (id) SELECT id FROM obs_general WHERE time1 > 0'
    assert query_capture.inner_select(text) == 'SELECT id FROM obs_general WHERE time1 > 0'


def test_a_capture_is_written_as_plain_sql_with_its_tags(tmp_path: Path) -> None:
    """Tags, URLs, connections and multi-line statements are in the file, each statement
    ended by one semicolon."""
    blocks = [
        Block(
            tag='pages.empty/page_1',
            url='api/data.json?page=1&limit=100',
            statements=[
                Statement(7, 'SELECT id\nFROM obs_general\nWHERE x = 1'),
                Statement(8, 'SET SESSION a = 1;'),
            ],
        ),
        Block(tag='search.empty/result_count', url='__api/meta/result_count.json?reqno=1'),
    ]
    path = tmp_path / 'queries.sql'
    query_capture.write_capture(path, blocks)
    assert path.read_text(encoding='utf-8') == (
        '-- Captured by benchmarks/bench_db.py --dump-queries from the harness-owned server.\n'
        '-- Regenerate it; do not edit it.\n'
        '\n'
        '-- block: pages.empty/page_1 api/data.json?page=1&limit=100\n'
        '-- statement: connection 7\n'
        'SELECT id\nFROM obs_general\nWHERE x = 1;\n'
        '-- statement: connection 8\n'
        'SET SESSION a = 1;\n'
        '\n'
        '-- block: search.empty/result_count __api/meta/result_count.json?reqno=1\n'
    )


def test_the_analyze_tree_is_summarized_from_its_top_and_its_tables() -> None:
    """Rows returned come from the top iterator, rows examined from the table accesses."""
    summary = query_capture.summarize_analyze(ANALYZE_TREE)
    assert summary['top_rows'] == 100.0
    assert summary['top_last_row_ms'] == 3.25
    assert summary['tables'] == {'cache_12': 100.0, 'obs_general': 100.0}
    assert summary['rows_examined'] == 200.0


def test_an_empty_tree_reads_as_nothing_examined() -> None:
    """A statement with no iterator reads as zero rows, not as a failure."""
    assert query_capture.summarize_analyze('-> Rows fetched before execution')['top_rows'] == 0.0


def test_access_types_are_read_from_every_table_in_the_plan() -> None:
    """Nested tables are found wherever the JSON plan puts them."""
    plan = {
        'query_block': {
            'nested_loop': [
                {'table': {'table_name': 'cache_1', 'access_type': 'ALL'}},
                {'table': {'table_name': 'obs_general', 'access_type': 'eq_ref'}},
            ]
        }
    }
    assert query_capture.access_types(json.dumps(plan)) == {
        'cache_1': 'ALL',
        'obs_general': 'eq_ref',
    }


def test_times_and_rows_in_exponent_notation_are_read() -> None:
    """MySQL prints a very small time as ``952e-6``; that line still counts its rows."""
    tree = (
        '-> Nested loop inner join  (cost=0.7 rows=1) (actual time=0.00377..0.00386 rows=1 loops=1)\n'
        '    -> Table scan on cache_15  (cost=0.35 rows=1) (actual time=952e-6..0.00126 rows=1 loops=1)\n'
        '    -> Single-row index lookup on obs_general using PRIMARY (id=cache_15.id)  '
        '(cost=0.35 rows=1) (actual time=0.00161..1.5e+3 rows=1.2e+3 loops=1)\n'
    )
    summary = query_capture.summarize_analyze(tree)
    assert summary['tables'] == {'cache_15': 1.0, 'obs_general': 1200.0}
    assert summary['rows_examined'] == 1201.0


def test_an_iterator_without_a_cost_estimate_is_read() -> None:
    """MySQL prints no cost for some iterators; the top one still gives the rows returned."""
    tree = (
        '-> Count rows in cache_1  (actual time=0.05..0.05 rows=1 loops=1)\n'
        '-> Table scan on cache_1  (cost=1.1 rows=8) (actual time=0.01..0.02 rows=8 loops=1)\n'
    )
    summary = query_capture.summarize_analyze(tree)
    assert summary['top_rows'] == 1.0
    assert summary['top_last_row_ms'] == 0.05
    assert summary['tables'] == {'cache_1': 8.0}


def test_a_single_iterator_without_a_cost_estimate_is_not_empty() -> None:
    """One cost-free iterator is the whole tree, not an empty one."""
    summary = query_capture.summarize_analyze(
        '-> Table scan on <temporary>  (actual time=6.3..6.3 rows=8 loops=1)'
    )
    assert summary['top_rows'] == 8.0
    assert summary['top_last_row_ms'] == 6.3


def test_a_write_select_after_a_quoted_keyword_is_planned_from_its_select() -> None:
    """A keyword inside a quoted value does not start the planned SELECT."""
    text = "INSERT INTO cache_1 (note, id) SELECT 'with select', id FROM obs_general"
    assert query_capture.inner_select(text) == "SELECT 'with select', id FROM obs_general"


def test_a_plan_shape_keeps_the_tree_and_drops_the_measurements() -> None:
    """Estimates, times and numbers go; iterators, their order and their names stay."""
    assert query_capture.plan_shape(ANALYZE_TREE) == (
        '-> Limit: ? row(s)\n'
        '    -> Nested loop inner join\n'
        '        -> Table scan on cache_?\n'
        '        -> Single-row index lookup on obs_general using PRIMARY (id=cache_?.id)'
    )


def test_a_plan_shape_tells_join_orders_apart_and_keeps_digits_in_names() -> None:
    """The same tables joined the other way round are another shape."""
    walk = (
        '-> Nested loop inner join  (cost=9 rows=9) (actual time=1..2 rows=9 loops=1)\n'
        '    -> Index scan on obs_general using time1  (cost=1 rows=9) (never executed)\n'
        '    -> Filter: (obs_ring_geometry.ring_radius1 > 70000.5)  (rows=1)\n'
    )
    scan = (
        '-> Nested loop inner join  (cost=9 rows=9) (actual time=1..2 rows=9 loops=1)\n'
        '    -> Filter: (obs_ring_geometry.ring_radius1 > 80000)  (rows=1)\n'
        '    -> Index scan on obs_general using time1  (cost=1 rows=9) (never executed)\n'
    )
    assert 'using time1' in query_capture.plan_shape(walk)
    assert 'ring_radius1 > ?' in query_capture.plan_shape(walk)
    assert query_capture.shape_id(query_capture.plan_shape(walk)) != query_capture.shape_id(
        query_capture.plan_shape(scan)
    )
    assert len(query_capture.shape_id(query_capture.plan_shape(walk))) == (
        query_capture.SHAPE_ID_DIGITS
    )


def test_each_execution_s_plan_shape_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read whose plan changed between executions keeps every execution's shape."""
    other = ANALYZE_TREE.replace('Nested loop inner join', 'Inner hash join')
    trees = iter([ANALYZE_TREE, ANALYZE_TREE, other, ANALYZE_TREE, other])

    def fake_query(_connection: object, text: str) -> list[tuple[str]]:
        """Answer each EXPLAIN as the server would."""
        if text.startswith('EXPLAIN ANALYZE'):
            return [(next(trees),)]
        if text.startswith('EXPLAIN FORMAT=JSON'):
            return [('{}',)]
        return []

    monkeypatch.setattr(query_capture, 'query', fake_query)
    block = Block('search.x/count', 'api/x', [Statement(1, 'SELECT 1 FROM cache_12')])
    plan = query_capture.replay(object(), [block])[0]['plan']
    first = query_capture.shape_id(query_capture.plan_shape(ANALYZE_TREE))
    second = query_capture.shape_id(query_capture.plan_shape(other))
    assert plan['shapes'] == [first, first, second, first, second]
    assert plan['shape_trees'] == {
        first: query_capture.plan_shape(ANALYZE_TREE),
        second: query_capture.plan_shape(other),
    }


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('ring_radius1 > 70000.5', 'ring_radius1 > ?'),
        ('ring_radius1 > 80000', 'ring_radius1 > ?'),
        ('ring_radius1 > -70000.5', 'ring_radius1 > ?'),
        ('(x >= -1.2e+3)', '(x >= ?)'),
        ('x-5', 'x-?'),
        ('(x)-5', '(x)-?'),
        ('x - 5', 'x - ?'),
        ('x -5', 'x -?'),
        ('`x` -5', '`x` -?'),
        ('3 -5', '? -?'),
        ('x BETWEEN -5 AND -3', 'x BETWEEN ? AND ?'),
        ('x > 1 and -5 < y', 'x > ? and ? < y'),
        ('IN (-5, -3)', 'IN (?, ?)'),
        ('cache_12.id', 'cache_?.id'),
        ('using time1', 'using time1'),
    ],
)
def test_a_literal_is_one_placeholder_whatever_its_form(text: str, expected: str) -> None:
    """Digits, decimals, exponent and a unary minus go; an operator and a name's digit stay."""
    assert query_capture.normalize_numbers(text) == expected
