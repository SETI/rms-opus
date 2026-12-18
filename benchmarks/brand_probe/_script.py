"""The statements a session sends for each captured statement, on either brand.

Both brands are driven by the same script: for every executed statement a `Unit` names
what is sent before the clock starts, what is sent while it runs, whether the rows are
fetched inside it, and what is sent after it stops. Only the text differs between the
brands (`Dialect`), so ``python -m benchmarks.brand_probe show`` prints exactly what a
session would send.

- A read is timed from its execution through the fetch of its last row.
- A locking read is timed the same way inside a transaction begun before the clock starts
  and rolled back after it stops.
- A build (``INSERT ... SELECT``) is two units. The build itself runs first, at the
  statement's place, as the request issued it: its target's definition is created empty
  in the scratch schema, a transaction is begun, and the clock runs from the insert into
  the scratch table through the commit; the scratch table is dropped after. Its
  ``SELECT`` alone follows, executed and fetched like a read.
- A statement that carried ``MAX_EXECUTION_TIME`` keeps it on MySQL, where the hint stays
  in its text; on PostgreSQL the same limit is set as ``statement_timeout`` before the
  clock starts and reset after it stops.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from benchmarks.bench_server import quote_identifier as mysql_quote
from benchmarks.brand_probe._catalog import ProbeKind
from benchmarks.pg_dialect import quote_identifier as pg_quote
from benchmarks.pg_dialect import session_settings

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from benchmarks.brand_probe._catalog import ProbeBlock, ProbeStatement

#: The brands a session can run on.
MYSQL = 'mysql'
POSTGRESQL = 'postgresql'
BRANDS = (MYSQL, POSTGRESQL)

#: The schema the builds write into, on either brand, unless a session names another.
DEFAULT_SCRATCH_SCHEMA = 'bench_probe_scratch'

#: The PostgreSQL setting a statement's execution-time limit is set with.
TIMEOUT_SETTING = 'statement_timeout'

#: A setting a planner variant may name: a lower-case identifier.
_SETTING_NAME = re.compile(r'^[a-z_][a-z0-9_]*$')


class Part(StrEnum):
    """Which measurement of a statement a unit times."""

    #: A read's, or a locking read's, execution and fetch.
    STATEMENT = 'statement'
    #: A build's ``SELECT`` alone, executed and fetched.
    SELECT = 'select'
    #: A build's insert into a scratch table, through its commit.
    BUILD = 'build'


@dataclass(frozen=True)
class Dialect:
    """The statement texts one brand needs beside the captured statements.

    Attributes:
        brand: `MYSQL` or `POSTGRESQL`.
        begin: The statement that begins a transaction.
        quote: Quotes an identifier.
        like_table: Given the quoted scratch table and the quoted source table, the
            statement that creates the one empty with the other's definition.
        set_timeout: Given milliseconds, the statements that limit the next statement to
            them, or none where the statement carries its own limit.
        reset_timeout: The statements that lift that limit again.
        setting: Given a setting's name and value, the statement that sets it for the
            session.
    """

    brand: str
    begin: str
    quote: Callable[[str], str]
    like_table: Callable[[str, str], str]
    set_timeout: Callable[[int], tuple[str, ...]]
    reset_timeout: tuple[str, ...]
    setting: Callable[[str, str], str]

    def qualified(self, schema: str, table: str) -> str:
        """Return a table's name qualified by its schema.

        Parameters:
            schema: The schema.
            table: The table.

        Returns:
            Both quoted, joined by a dot.
        """
        return f'{self.quote(schema)}.{self.quote(table)}'


def _pg_literal(value: str) -> str:
    """Quote a string literal for PostgreSQL with ``standard_conforming_strings`` on."""
    return "'" + value.replace("'", "''") + "'"


def _mysql_setting(name: str, value: str) -> str:
    """Refuse a planner variant on MySQL, which declares none."""
    raise ValueError(f'MySQL has no planner variant setting ({name} = {value})')


def _pg_setting(name: str, value: str) -> str:
    """Set a PostgreSQL setting for the session."""
    if _SETTING_NAME.match(name) is None:
        raise ValueError(f'{name!r} is not a setting name')
    return f'SET {name} TO {_pg_literal(value)}'


MYSQL_DIALECT = Dialect(
    brand=MYSQL,
    begin='START TRANSACTION',
    quote=mysql_quote,
    like_table=lambda scratch, source: f'CREATE TABLE {scratch} LIKE {source}',
    set_timeout=lambda milliseconds: (),
    reset_timeout=(),
    setting=_mysql_setting,
)

POSTGRESQL_DIALECT = Dialect(
    brand=POSTGRESQL,
    begin='BEGIN',
    quote=pg_quote,
    # INCLUDING ALL copies defaults, constraints and indexes but no foreign key, as
    # MySQL's CREATE TABLE ... LIKE does.
    like_table=lambda scratch, source: f'CREATE TABLE {scratch} (LIKE {source} INCLUDING ALL)',
    set_timeout=lambda milliseconds: (f'SET {TIMEOUT_SETTING} TO {int(milliseconds)}',),
    reset_timeout=(f'RESET {TIMEOUT_SETTING}',),
    setting=_pg_setting,
)

DIALECTS = {MYSQL: MYSQL_DIALECT, POSTGRESQL: POSTGRESQL_DIALECT}


@dataclass(frozen=True)
class Unit:
    """One timed measurement of one statement.

    Attributes:
        statement: The captured statement.
        part: Which measurement it is.
        before: Sent before the clock starts.
        timed: Sent while the clock runs, in order.
        fetch: Whether every row of the last timed statement is fetched inside the clock.
        after: Sent after the clock stops, when the timed statements succeeded.
        recover: Sent instead of `after` when a timed statement failed, to leave the
            connection as `after` would have.
        plan: The statement whose plan is recorded for the unit, or None.
    """

    statement: ProbeStatement
    part: Part
    before: tuple[str, ...]
    timed: tuple[str, ...]
    fetch: bool
    after: tuple[str, ...]
    recover: tuple[str, ...]
    plan: str | None


@dataclass(frozen=True)
class Script:
    """What a session sends on one brand.

    Attributes:
        dialect: The brand's statement texts.
        schema: The schema holding the copied rows: the connection's default schema on
            MySQL, the search path on PostgreSQL.
        scratch_schema: The schema the builds write into.
        mysql_setup: The statements that put a MySQL connection in the capture's session
            state (`benchmarks.brand_probe._catalog.mysql_session_setup`).
    """

    dialect: Dialect
    schema: str
    scratch_schema: str
    mysql_setup: tuple[str, ...] = ()

    def setup(self, settings: Mapping[str, str]) -> tuple[str, ...]:
        """Return the statements a new connection runs before a block, untimed.

        Parameters:
            settings: A planner variant's settings, empty for the server as configured.

        Returns:
            On MySQL the capture's session state; on PostgreSQL
            `benchmarks.pg_dialect.session_settings`; then each of the settings.
        """
        if self.dialect.brand == MYSQL:
            base = self.mysql_setup
        else:
            base = session_settings(self.schema)
        return (*base, *(self.dialect.setting(name, value) for name, value in settings.items()))

    def select_text(self, statement: ProbeStatement) -> str:
        """Return the text of a statement's rows on this brand.

        Parameters:
            statement: An executed statement.

        Returns:
            A read's text, or a build's ``SELECT``.
        """
        translation = statement.translation
        if self.dialect.brand == MYSQL:
            assert statement.mysql_select is not None
            return statement.mysql_select
        text = translation.select if statement.kind is ProbeKind.BUILD else translation.sql
        assert text is not None
        return text

    def _timeout(self, statement: ProbeStatement) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return what limits a statement's time before it and lifts the limit after."""
        milliseconds = statement.translation.statement_timeout_ms
        if milliseconds is None:
            return (), ()
        before = self.dialect.set_timeout(milliseconds)
        return before, self.dialect.reset_timeout if len(before) > 0 else ()

    def _drop_scratch(self, table: str) -> str:
        """Return the statement that drops a build's scratch table, if it exists."""
        return f'DROP TABLE IF EXISTS {self.dialect.qualified(self.scratch_schema, table)}'

    def clean_up(self, block: ProbeBlock) -> tuple[str, ...]:
        """Return what a kept connection is sent after each execution of a block, untimed.

        Every unit leaves its connection as it found it; these make sure of it, so nothing
        reaches the next block: the statement limit lifted where the brand sets one, and
        the scratch table of each of the block's builds dropped. A transaction left open
        is the session's to roll back, since only the connection can say whether one is.

        Parameters:
            block: The block.

        Returns:
            The statements, in order.
        """
        drops = {
            self._drop_scratch(statement.translation.target_table): None
            for statement in block.statements
            if statement.kind is ProbeKind.BUILD and statement.translation.target_table is not None
        }
        return (*self.dialect.reset_timeout, *drops)

    def _build(self, statement: ProbeStatement) -> Unit:
        """Return the unit that times a build into a scratch table."""
        translation = statement.translation
        assert translation.target_table is not None
        dialect = self.dialect
        scratch = dialect.qualified(self.scratch_schema, translation.target_table)
        source = dialect.qualified(self.schema, translation.target_table)
        # A build that names no columns fills them in order, which the scratch table, made
        # like the source, keeps.
        columns = ','.join(dialect.quote(column) for column in translation.target_columns)
        listed = f' ({columns})' if len(columns) > 0 else ''
        insert = f'INSERT INTO {scratch}{listed} {self.select_text(statement)}'
        drop = self._drop_scratch(translation.target_table)
        return Unit(
            statement=statement,
            part=Part.BUILD,
            before=(drop, dialect.like_table(scratch, source), dialect.begin),
            timed=(insert, 'COMMIT'),
            fetch=False,
            after=(drop,),
            recover=('ROLLBACK', drop),
            plan=None,
        )

    def units(self, statement: ProbeStatement) -> tuple[Unit, ...]:
        """Return the units that time one statement.

        Parameters:
            statement: A captured statement.

        Returns:
            No unit for a statement that is not executed; one for a read or a locking read;
            for a build, the build then its ``SELECT`` alone.
        """
        if statement.kind not in {ProbeKind.READ, ProbeKind.LOCKING_READ, ProbeKind.BUILD}:
            return ()
        text = self.select_text(statement)
        limit, lift = self._timeout(statement)
        if statement.kind is ProbeKind.LOCKING_READ:
            before = (self.dialect.begin, *limit)
            after = ('ROLLBACK', *lift)
            read = Unit(statement, Part.STATEMENT, before, (text,), True, after, after, text)
            return (read,)
        part = Part.SELECT if statement.kind is ProbeKind.BUILD else Part.STATEMENT
        read = Unit(statement, part, limit, (text,), True, lift, lift, text)
        if statement.kind is ProbeKind.BUILD:
            return (self._build(statement), read)
        return (read,)

    def block_units(self, block: ProbeBlock) -> tuple[Unit, ...]:
        """Return the units of a block's executed statements, in order.

        Parameters:
            block: The block.

        Returns:
            Every unit of every statement, in the block's order.
        """
        return tuple(unit for statement in block.statements for unit in self.units(statement))

    def describe(self, block: ProbeBlock, settings: Mapping[str, str]) -> str:
        """Render what a session sends for one block, as SQL comments and statements.

        Parameters:
            block: The block.
            settings: A planner variant's settings, empty for the server as configured.

        Returns:
            The set-up statements a connection opened for the block runs (each cold
            execution's; a warm pass's kept connection runs them once), then each
            statement in order: for each of its units the statements sent, each marked
            untimed or timed, the fetch noted; for a statement not executed, a comment
            naming its kind and reason. Last, what a kept connection is sent after each
            execution (`clean_up`).
        """
        lines = [
            f'-- block: {block.tag} {block.url}',
            '-- connect (untimed; a warm pass keeps one connection for every block)',
        ]
        lines += [f'{text};  -- setup' for text in self.setup(settings)]
        for statement in block.statements:
            units = self.units(statement)
            if len(units) == 0:
                reason = statement.translation.reason or 'not executed'
                lines.append(f'-- {statement.key} {statement.kind.value}: {reason}')
            for unit in units:
                lines.append(f'-- {statement.key} {statement.kind.value} {unit.part.value}')
                lines += [f'{text};  -- untimed' for text in unit.before]
                last = len(unit.timed) - 1
                lines += [
                    f'{text};  -- timed{", fetch every row" if unit.fetch and i == last else ""}'
                    for i, text in enumerate(unit.timed)
                ]
                lines += [f'{text};  -- untimed' for text in unit.after]
        lines.append('-- after each execution on a kept connection (untimed)')
        lines.append('-- ROLLBACK when a transaction is open')
        lines += [f'{text};  -- clean-up' for text in self.clean_up(block)]
        return '\n'.join(lines)


@dataclass(frozen=True)
class ScratchSchema:
    """The statements that make, recognize and drop the scratch schema on one brand.

    The probe drops its scratch schema when a session ends, so it never takes over a
    schema it did not make: the schema it makes holds `SCRATCH_MARK_TABLE`, and a session
    refuses a schema of the name that exists without that table. One that has it, left
    by a session that could not drop it, is dropped and made again.

    Attributes:
        exists: Counts the schemas of a name, given the name as its one parameter.
        marked: Counts the mark tables in a schema, given the schema and the table.
        create: Make the schema and its mark, in order.
        drop: Drop the schema and what it holds.
    """

    exists: str
    marked: str
    create: tuple[str, ...]
    drop: str


#: The table the probe makes in its scratch schema, marking the schema as its own.
SCRATCH_MARK_TABLE = 'brand_probe_scratch_mark'


def scratch_schema_statements(dialect: Dialect, scratch_schema: str) -> ScratchSchema:
    """Return the statements that make, recognize and drop the scratch schema.

    Parameters:
        dialect: The brand's statement texts.
        scratch_schema: The schema.

    Returns:
        The statements. Both brands answer the two counts from ``information_schema``,
        with ``%s`` placeholders, which both drivers fill.
    """
    quoted = dialect.quote(scratch_schema)
    mark = f'CREATE TABLE {dialect.qualified(scratch_schema, SCRATCH_MARK_TABLE)} (id INTEGER)'
    exists = 'SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name = %s'
    marked = (
        'SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = %s AND table_name = %s'
    )
    if dialect.brand == MYSQL:
        create, drop = f'CREATE DATABASE {quoted}', f'DROP DATABASE IF EXISTS {quoted}'
    else:
        create, drop = f'CREATE SCHEMA {quoted}', f'DROP SCHEMA IF EXISTS {quoted} CASCADE'
    return ScratchSchema(exists=exists, marked=marked, create=(create, mark), drop=drop)


def describe_session(
    script: Script, blocks: Sequence[ProbeBlock], settings: Mapping[str, str]
) -> str:
    """Render what a session sends for several blocks.

    Parameters:
        script: The brand's script.
        blocks: The blocks.
        settings: A planner variant's settings, empty for the server as configured.

    Returns:
        The scratch schema's check and create, each block's `Script.describe`, and the
        drop.
    """
    scratch = scratch_schema_statements(script.dialect, script.scratch_schema)
    first = [
        f'-- once, untimed: refused if {script.scratch_schema} exists without '
        f'{SCRATCH_MARK_TABLE}; dropped first if it has it',
        *(f'{text};  -- once, untimed' for text in scratch.create),
    ]
    parts = ['\n'.join(first)]
    parts += [script.describe(block, settings) for block in blocks]
    parts.append(f'{scratch.drop};  -- once, untimed')
    return '\n\n'.join(parts) + '\n'
