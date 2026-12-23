"""Copy one MySQL import into PostgreSQL value for value, and time both servers' loads alike.

The copy puts the rows of one MySQL import on both servers: a probe times the same
statements on each and compares those that return the same rows, the web benchmark
runs the application on the copy, and an import made directly on PostgreSQL is compared
with the copy of a MySQL import of the same holdings. Its actions, each ``python -m
benchmarks.brand_copy ACTION --dir DIR``:

``dump --schema S``
    With MySQL running: record every base table's definition (columns, types,
    nullability, character sets and collations, primary, secondary and unique keys with
    their prefix lengths, foreign keys, ``AUTO_INCREMENT`` state) and every view's, then
    write each table's rows in primary-key order to a row file in the text form both
    servers' bulk loaders read (`benchmarks.brand_copy._values`). The source is only read.
``profile``
    With MySQL running: measure the text profile the translator
    (`benchmarks.pg_dialect`) reads, and a second file of the facts behind it
    (`benchmarks.brand_copy._profile`).
``load-postgresql``
    With PostgreSQL running: load the dump into a schema of the source's name in the
    probe's database (`benchmarks.brand_copy._postgres`), laid out by the import's
    PostgreSQL table layout (`opus_import.importdb.pg_layout`, read from the dump's
    catalog by `benchmarks.brand_copy._pg_layout`), its text columns in the
    collation ``--text-collation`` names (``C`` unless given), which the load creates in
    the copy's schema from ``--icu-locale``, nondeterministic with
    ``--nondeterministic``, when that is given; or, with ``--application-layout``, in the
    layout the web application runs on, each column typed by its class
    (`benchmarks.brand_copy._layout`); its rows written to the WAL only with
    ``--logged-rows``; and record the timings and sizes as a ``brand_load`` run in the
    label's ``postgresql`` result file.
``load-mysql``
    With MySQL running: load the same files into a new schema on MySQL in the same order
    of work (`benchmarks.brand_copy._mysql_load`), and record a ``brand_load`` run in
    the label's ``mysql`` result file. ``drop-reload`` drops that schema.
``verify``
    With both servers running: prove the source, the reload and the PostgreSQL copy in
    ``--database`` hold the same rows and values, and that both loads ran to their end
    and left every key, foreign key and view (`benchmarks.brand_copy._verify`); a
    difference fails the command and names the copy and what differs. The verification
    is recorded for that database (`benchmarks.brand_copy._record`).
``sizes --server source|reload|postgresql``
    Print a copy's per-table rows and bytes (`benchmarks.brand_copy._sizes`).

Both loads use one connection, the tables in name order, and rows streamed from the
client (``COPY FROM STDIN``, ``LOAD DATA LOCAL``); each sizes its index builds by the
import's rule, MySQL's for a statement building all of a table's keys and PostgreSQL's
for each index alone (`benchmarks.brand_copy._index_rule`). Each step is timed per
table and summed by phase (`benchmarks.brand_copy._timings`).

A probe run that uses a copy calls `read_verified_copy`, which returns the
`VerifiedCopy` only when ``verify`` found it exact and neither the dump nor the text
profile has changed since, and raises `CopyError` otherwise. It reads files alone and
connects to no server, so the run then checks that each live copy it reads is still the
load that was verified, by comparing that copy's completion record
(`read_postgres_completion`, `read_mysql_completion`) with the one the verification
recorded (`completion_problems`). A web run that serves the application from a copy
does the same, and also requires the completion record the copy's load left
(`read_postgres_completion`) to name `APPLICATION_LAYOUT` as its ``layout``. A probe
run refuses a copy that holds rows a web run saved and did not put back
(`pending_saved_rows`); the next web run puts them back.
"""

from benchmarks.brand_copy._cli import main
from benchmarks.brand_copy._definition import CopyError
from benchmarks.brand_copy._layout import APPLICATION_LAYOUT
from benchmarks.brand_copy._mysql_load import read_mysql_completion
from benchmarks.brand_copy._postgres import (
    DEFAULT_DATABASE,
    SAVED_MARK,
    SAVED_SUFFIX,
    pending_saved_rows,
    read_postgres_completion,
)
from benchmarks.brand_copy._record import VerifiedCopy, completion_problems, read_verified_copy

__all__ = [
    'APPLICATION_LAYOUT',
    'DEFAULT_DATABASE',
    'SAVED_MARK',
    'SAVED_SUFFIX',
    'CopyError',
    'VerifiedCopy',
    'completion_problems',
    'main',
    'pending_saved_rows',
    'read_mysql_completion',
    'read_postgres_completion',
    'read_verified_copy',
]
