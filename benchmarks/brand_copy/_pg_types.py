"""The copy's text collations: the one a load gives every text column, and the catalog's record.

The types, collations, names and statements of a PostgreSQL copy are the import's layout
rules (`opus_import.importdb.pg_layout`), which `benchmarks.brand_copy._pg_layout` reads
a dump's catalog for. Outside the application layout every text column gets one
collation (`TextCollation`): ``"C"`` unless the load names another the database has, or
one the load creates in the copy's schema from an ICU locale; every index on text
inherits it. A load records each collation as the catalog defines it
(`read_collation`), and ``verify`` compares that record with what the catalog says.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import psycopg

from benchmarks.brand_copy._definition import CopyError
from opus_import.importdb.pg_layout.column_types import C_COLLATION_NAME, Collation

#: The collation of every text column, unless the load names another.
DEFAULT_TEXT_COLLATION = C_COLLATION_NAME

#: The provider each letter of ``pg_collation.collprovider`` stands for.
COLLATION_PROVIDERS = {'b': 'builtin', 'c': 'libc', 'd': 'default', 'i': 'icu'}


@dataclass(frozen=True)
class TextCollation(Collation):
    """The collation every text column of a load gets outside the application layout.

    Either the database has it already, and a text column names it as the load's
    connection finds it, or the load creates it in the copy's schema, before any table,
    from an ICU locale, and a text column names it qualified by that schema. A created
    collation is dropped with the schema.

    Raises:
        CopyError: For a nondeterministic collation without an ICU locale, since only a
            created collation can be one, or for an empty ICU locale.
    """

    def __post_init__(self) -> None:
        """Refuse the combinations that name no collation the load can give."""
        if self.icu_locale is None and not self.deterministic:
            raise CopyError(
                'a nondeterministic collation is one the load creates: give its ICU locale '
                'with --icu-locale'
            )
        if self.icu_locale is not None and self.icu_locale.strip() == '':
            raise CopyError('the ICU locale of the collation to create is empty')

    def create_statement(self, schema: str, *, if_not_exists: bool = False) -> str:
        """Return the statement that creates the collation in the copy's schema.

        Parameters:
            schema: The copy's schema.
            if_not_exists: True to leave alone a collation of that name the schema has.

        Returns:
            ``CREATE COLLATION`` with provider ``icu``, the locale and the determinism.

        Raises:
            CopyError: For a collation the load does not create.
        """
        if not self.created:
            raise CopyError(f'collation {self.name!r} is not one the load creates')
        return super().create_statement(schema, if_not_exists=if_not_exists)


#: The collation of every text column unless the load is given another.
C_COLLATION = TextCollation()

#: The columns of ``pg_collation`` and its namespace that define a collation, in the
#: order `collation_definition` reads them. The ICU or built-in locale is the column
#: ``colllocale`` from PostgreSQL 17 and ``colliculocale`` in 16, so it is read from the
#: row as JSON, which names neither column where the server lacks it.
COLLATION_COLUMNS = (
    'cn.nspname, co.collname, co.collprovider, '
    "coalesce(to_jsonb(co) ->> 'colllocale', to_jsonb(co) ->> 'colliculocale', co.collcollate), "
    'co.collisdeterministic, co.collversion'
)


def collation_definition(row: tuple[Any, ...]) -> dict[str, Any]:
    """Return a collation's definition from a catalog row of `COLLATION_COLUMNS`.

    Parameters:
        row: The schema, name, provider letter, locale, determinism and version.

    Returns:
        ``schema``, ``name``, ``provider`` (``libc``, ``icu``, ``builtin`` or
        ``default``), ``locale`` (the ICU or built-in locale, or libc's ``LC_COLLATE``),
        ``deterministic``, and ``version``, the provider's collation version the catalog
        recorded (None where it records none).
    """
    schema, name, provider, locale, deterministic, version = row
    return {
        'schema': str(schema),
        'name': str(name),
        'provider': COLLATION_PROVIDERS.get(str(provider), str(provider)),
        'locale': None if locale is None else str(locale),
        'deterministic': bool(deterministic),
        'version': None if version is None else str(version),
    }


def read_collation(connection: psycopg.Connection[Any], reference: str) -> dict[str, Any]:
    """Read a collation's definition from the catalog, found as a ``COLLATE`` clause finds it.

    Parameters:
        connection: A connection to the database.
        reference: The collation's name as a ``COLLATE`` clause writes it
            (`TextCollation.reference`).

    Returns:
        Its definition (`collation_definition`).
    """
    row = connection.execute(
        f'SELECT {COLLATION_COLUMNS} FROM pg_collation co '  # nosec B608 - fixed columns
        'JOIN pg_namespace cn ON cn.oid = co.collnamespace WHERE co.oid = %s::regcollation',
        [reference],
    ).fetchone()
    assert row is not None
    return collation_definition(row)
