"""What is expected to differ between a copied MySQL import and a direct PostgreSQL import.

The comparer compares everything it reads (`benchmarks.pg_compare`) by equality but what a
class here names, which it leaves out or compares by the class's rule instead, and says so
in its report (`ExpectedDifference`). Each class states its reason. A difference no class
names is a difference, whatever it is.

The classes, by key (`EXPECTED`):

``django_tables``
    The tables Django's migrations create (``auth_*`` and ``django_*``) are left out,
    structure and rows. A copy carries them as the copy's type map gives MySQL's tables;
    a direct import has them as Django's PostgreSQL backend creates them. The golden suite
    on the directly imported database is their test.
``identity_restart``
    An identity's next value is compared as at least one past the largest id its column
    holds, on each side. A copy restarts an identity past MySQL's counter, which MySQL's
    ``AUTO_INCREMENT`` advanced past every id written, ids that carried their own value
    included; a PostgreSQL identity is not advanced by such rows, and the import sets it
    past the largest id it wrote.
``not_null_names``
    The NOT NULL constraints PostgreSQL 18 and later record are compared by the column each
    is of, with everything the catalog holds of them but their names (definition,
    validity, ``NO INHERIT``, inheritance, enforcement): the server names each after the
    table it was created under, which for a table the import swapped in is its temporary
    name.
``run_facts``
    Columns that record the import run rather than the holdings -- when a bundle or a
    process started, finished or last reported, a process's operating-system id and its
    log's path -- are left out of the rows. Two runs of one import differ in them however
    alike they are.
``unordered_lists``
    A JSON list a column holds at a path `UNORDERED_LISTS` names is digested with its
    entries sorted, so that it is compared as a collection: an entry changed, missing or
    repeated is a difference, the order of the entries is not. Only the lists named are
    so compared; every other JSON list keeps its order. ``obs_preview.preview_images``'s
    ``viewables`` is the one named: the import takes it from ``PdsViewSet.to_dict`` of
    the ``pdsfile`` package (``pdsfile/pdsviewable.py``), which lists the members of a
    Python set, in an order that method's own description says is not stable across
    processes. Two imports of the same holdings, on either brand, list them in
    different orders.
``copy_record``
    The schema's own comment is left out on a side where it is a completion record of
    ``brand_copy``, recognized by the reader ``brand_copy`` reads its records back with
    (`copy_record`). ``brand_copy`` writes the record on the schema it made as its load's
    last step: it says how and when the schema was made, not what the import derived
    from the holdings, and two copies made at different moments differ in it. A schema
    comment that is not a record is compared on either side, against no comment or
    another comment; comments on everything in the schema are compared. The report
    names each side that held a record.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from benchmarks.brand_copy._record import read_completion

if TYPE_CHECKING:
    from benchmarks.pg_compare._model import ColumnShape


@dataclass(frozen=True)
class ExpectedDifference:
    """One class of expected difference.

    Attributes:
        key: Its name in a report.
        rule: What the comparer does in its place: leaves something out, or compares it by
            another rule.
        reason: Why the two imports differ there.
    """

    key: str
    rule: str
    reason: str


DJANGO_TABLES = ExpectedDifference(
    key='django_tables',
    rule="the tables Django's migrations create (auth_*, django_*) are left out, structure "
    'and rows',
    reason="a copy carries MySQL's as the copy's type map gives them; a direct import has "
    "them as Django's PostgreSQL backend creates them; the golden suite on the direct "
    'import is their test',
)

IDENTITY_RESTART = ExpectedDifference(
    key='identity_restart',
    rule="an identity's next value is compared as at least one past the largest id its "
    'column holds, on each side',
    reason="a copy restarts past MySQL's AUTO_INCREMENT counter, which rows carrying their "
    'own id advanced; a PostgreSQL identity is not advanced by them, and the import restarts '
    'it past the largest id it wrote',
)

NOT_NULL_NAMES = ExpectedDifference(
    key='not_null_names',
    rule='NOT NULL constraints are compared by the column each is of, with everything but '
    'their names',
    reason='PostgreSQL 18 and later name each after the table it was created under, which '
    'for a table the import swapped in is its temporary name',
)

RUN_FACTS = ExpectedDifference(
    key='run_facts',
    rule='the columns that record the import run (when a bundle or a process started, '
    "finished or last reported; a process's operating-system id and log path) are left out "
    'of the rows',
    reason='two runs of one import differ in them however alike they are',
)

UNORDERED_LIST = ExpectedDifference(
    key='unordered_lists',
    rule="obs_preview.preview_images' viewables list is digested with its entries sorted: "
    'an entry changed, missing or repeated is a difference, their order is not',
    reason='the import takes the list from PdsViewSet.to_dict of the pdsfile package '
    '(pdsfile/pdsviewable.py), which lists a Python set in an order its own description '
    'says is not stable across processes, so two imports on either brand order it '
    'differently',
)

COPY_RECORD = ExpectedDifference(
    key='copy_record',
    rule="the schema's own comment is left out on a side where it is a brand_copy completion "
    'record, as brand_copy reads one back (benchmarks.brand_copy._record.read_completion); '
    'any other comment on the schema, and every comment on what is in it, is compared',
    reason='brand_copy writes the record on the schema it made as the last step of its load: '
    'it says how and when that schema was made, not what the import derived from the '
    'holdings, and two copies made at different moments differ in it',
)

#: Every class, by key.
EXPECTED = {
    expected.key: expected
    for expected in (
        DJANGO_TABLES,
        IDENTITY_RESTART,
        NOT_NULL_NAMES,
        RUN_FACTS,
        UNORDERED_LIST,
        COPY_RECORD,
    )
}

#: The key of the schema's own comment among a snapshot's comments.
SCHEMA_COMMENT = 'schema'

#: The name prefixes of the tables Django's migrations create.
DJANGO_PREFIXES = ('auth_', 'django_')

#: The columns `RUN_FACTS` leaves out of the rows, by table.
RUN_FACT_COLUMNS = {
    'import_bundle': ('started_at', 'finished_at', 'process_id'),
    'import_process': ('pid', 'log_path', 'started_at', 'progress_at'),
}

#: The JSON lists `UNORDERED_LIST` compares as collections: by table and column, the
#: path of object keys from the document's top to the list.
UNORDERED_LISTS = {
    ('obs_preview', 'preview_images'): ('viewables',),
}


def table_left_out(name: str) -> ExpectedDifference | None:
    """Return the class that leaves a table out, or None when it is compared.

    Parameters:
        name: The table or view.

    Returns:
        `DJANGO_TABLES` for a table Django's migrations create, else None.
    """
    return DJANGO_TABLES if name.startswith(DJANGO_PREFIXES) else None


def column_left_out(table: str, column: ColumnShape) -> ExpectedDifference | None:
    """Return the class that leaves a column out of the rows, or None when it is digested.

    Parameters:
        table: The table.
        column: The column.

    Returns:
        `RUN_FACTS` for a column of `RUN_FACT_COLUMNS`, else None.
    """
    if column.name in RUN_FACT_COLUMNS.get(table, ()):
        return RUN_FACTS
    return None


def copy_record(comment: str | None) -> dict[str, Any] | None:
    """Return the completion record a schema's comment is, or None when it is not one.

    Parameters:
        comment: The schema's own comment, or None when it has none.

    Returns:
        The record as `benchmarks.brand_copy._record.read_completion` reads it back, or
        None for no comment or a comment that is not a record.
    """
    return read_completion(comment)


def unordered_list(table: str, column: ColumnShape) -> tuple[str, ...] | None:
    """Return the path of the JSON list a column's values hold unordered, or None.

    Parameters:
        table: The table.
        column: The column.

    Returns:
        The path of object keys to the list `UNORDERED_LISTS` names for the column, or
        None for a column it does not name.
    """
    return UNORDERED_LISTS.get((table, column.name))
