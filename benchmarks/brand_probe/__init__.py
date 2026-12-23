"""Time a capture's statements on MySQL and on PostgreSQL by the same rules, and compare.

The probe times the statements OPUS sends on MySQL, translated, not the ones it sends on
PostgreSQL. Both servers hold the rows of one MySQL import, copied by `benchmarks.brand_copy` into PostgreSQL and, by the same bulk
load, into a second MySQL schema (the reload), the three proved equal; the captured MySQL
statements (`benchmarks.query_capture`) are translated by `benchmarks.pg_dialect`, and a
**session** runs them on one server and records, per statement and execution, its time,
its row count and two checksums of its canonical rows. Sessions of the two brands are
compared afterwards, from their result files.

``python -m benchmarks.brand_probe run --brand mysql|postgresql --capture FILE --copy DIR
--scale S --side S --pr PR-nn --session NAME [--mysql-copy reload|source]
[--database NAME] [--memory-budget-gb G] [--pass cold|warm] [--block TAG]
[--repetitions N] [--no-variants]`` runs a session (`benchmarks.brand_probe._session`)
on a copy whose verification is clean, and appends it, as one run of kind
``brand_probe``, to the label's result file, whose name carries the brand. On MySQL it
times the copy's reload unless ``--mysql-copy source`` names the import-built schema. It
never starts a server, refuses a server that is not held to the memory budget in its
scope, and refuses to time while the other brand's harness-owned server runs.

``python -m benchmarks.brand_probe show --brand ... --capture FILE --copy DIR
[--mysql-copy ...] [--block TAG] [--variant NAME]`` prints every statement a session
would send on that brand, marked untimed or timed (`benchmarks.brand_probe._script`),
connecting to nothing.

``python -m benchmarks.brand_probe compare RESULT.json... [--differences DIR]`` prints
the Markdown comparison of one or more sessions of each brand
(`benchmarks.brand_probe._compare`, `benchmarks.brand_probe._timings`,
`benchmarks.brand_probe._render`), and writes the
first differing rows of each statement whose rows differ. ``benchmarks.compare`` does not
compare probe sessions; its ``--brands`` compares web sessions.

How rows are made comparable is `benchmarks.brand_probe._canonical`'s; the planner
variants and the limits a cold start is checked against are data, in
``scenarios/brand_probe.toml``.
"""

from benchmarks.brand_probe._canonical import (
    SINGLE_DIGITS,
    ColumnClass,
    RowChecksums,
    canonical_row,
    checksum_rows,
    number_text,
    single_text,
)
from benchmarks.brand_probe._catalog import (
    ProbeBlock,
    ProbeKind,
    ProbeStatement,
    mysql_session_setup,
    probe_blocks,
    top_level_clauses,
)
from benchmarks.brand_probe._cli import load_cold_start_limits, load_variants, main
from benchmarks.brand_probe._compare import (
    Comparison,
    Verdict,
    compare_sessions,
    load_sessions,
    rows_verdict,
)
from benchmarks.brand_probe._render import render
from benchmarks.brand_probe._script import Dialect, Part, Script, Unit
from benchmarks.brand_probe._session import RUN_KIND, Session, SessionPlan, Variant

__all__ = [
    'RUN_KIND',
    'SINGLE_DIGITS',
    'ColumnClass',
    'Comparison',
    'Dialect',
    'Part',
    'ProbeBlock',
    'ProbeKind',
    'ProbeStatement',
    'RowChecksums',
    'Script',
    'Session',
    'SessionPlan',
    'Unit',
    'Variant',
    'Verdict',
    'canonical_row',
    'checksum_rows',
    'compare_sessions',
    'load_cold_start_limits',
    'load_sessions',
    'load_variants',
    'main',
    'mysql_session_setup',
    'number_text',
    'probe_blocks',
    'render',
    'rows_verdict',
    'single_text',
    'top_level_clauses',
]
