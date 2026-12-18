"""What a finished load leaves behind, what a verification records, and how a run reads it.

A load proves it ran to its end by a **completion record** it writes as its last step,
inside the copy itself, so that nothing else can leave one and a load that fails half
way leaves none: on PostgreSQL it is the comment of the copy's schema, which the load
creates empty and drops again on ``--replace``; on MySQL it is a one-row view named
`COMPLETION_VIEW` in the reload schema, which the load creates empty. The record is
JSON naming the state of the dump it loaded (`dump_fingerprint`), and on PostgreSQL the
text profile it built the ``upper()`` twins from (`file_digest`), the text collation's
name and its definition as the catalog gave it (schema, provider, locale, determinism and
version), and whether the rows were written to the WAL. A load in the application layout
records, in place of the one collation, the layout (``layout``), each column's class
(``column_classes``), the string-search columns, each text class's collation definition
(``collations``), and the integer type each mult field's text column was converted to
(``mult_id_types``).

``verify`` writes one **verification record** per PostgreSQL database, under
`VERIFIED_DIR` in the dump directory (`verification_path`). Each load deletes the
records its copy is part of once its checks pass and before it changes anything, and
``verify`` deletes its own before it reads anything, so a record exists only for copies
that no load has changed since they were verified. `read_verified_copy` is how a run learns that a copy may be
used.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchmarks.brand_copy._definition import DEFINITION_FILE, CopyError, SchemaDefinition
from benchmarks.brand_copy._dump import rows_file

#: The view that holds a MySQL reload's completion record.
COMPLETION_VIEW = 'brand_copy_load'

#: The directory of verification records in a dump directory.
VERIFIED_DIR = 'verified'

#: The names a verification record's file may take: a database name that is a plain word.
_FILE_NAME = re.compile(r'[A-Za-z0-9_]+')

#: The bytes of a file read at a time while it is digested.
_DIGEST_CHUNK = 1 << 20


def file_digest(path: Path) -> str:
    """Return the SHA-256 of a file's bytes.

    Parameters:
        path: The file.

    Returns:
        The digest in hexadecimal.
    """
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(_DIGEST_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def dump_fingerprint(directory: Path, definition: SchemaDefinition) -> str:
    """Return a fingerprint of a dump's state that is cheap to take again.

    It covers ``definition.json`` byte for byte and each row file's size and modification
    time to the nanosecond, so that rewriting any file of the dump changes it, without
    reading the rows.

    Parameters:
        directory: The dump directory.
        definition: Its definition, which names the row files.

    Returns:
        The SHA-256 of those facts, in hexadecimal.

    Raises:
        CopyError: If a row file is missing.
    """
    digest = hashlib.sha256((directory / DEFINITION_FILE).read_bytes())
    for table in sorted(definition.tables, key=lambda t: t.name):
        path = rows_file(directory, table.name)
        if not path.exists():
            raise CopyError(f'{path} is missing: the dump is incomplete')
        status = path.stat()
        digest.update(f'\n{table.name}\t{status.st_size}\t{status.st_mtime_ns}'.encode())
    return digest.hexdigest()


def completion_record(fingerprint: str, **facts: Any) -> str:
    """Return a completion record's JSON text.

    Parameters:
        fingerprint: The dump's fingerprint (`dump_fingerprint`).
        facts: What else the load states, such as its text collation.

    Returns:
        The JSON, keys sorted, with the time the load finished in UTC.
    """
    finished = datetime.datetime.now(datetime.UTC).isoformat(timespec='seconds')
    return json.dumps({'dump': fingerprint, 'finished': finished, **facts}, sort_keys=True)


def read_completion(text: str | None) -> dict[str, Any] | None:
    """Read a completion record's JSON text.

    Parameters:
        text: The text found where the record belongs, or None when nothing is there.

    Returns:
        The record, or None when the text is absent or is not a record.
    """
    if text is None:
        return None
    try:
        record = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get('dump'), str):
        return None
    return record


def completion_problems(
    copy: str, record: dict[str, Any] | None, expected: dict[str, Any]
) -> list[str]:
    """Check a copy's completion record against what its verification expects.

    Parameters:
        copy: The copy's name in the messages, such as ``reload``.
        record: Its completion record, or None when it has none.
        expected: The record's entries that must hold these values, ``dump`` among them.

    Returns:
        One line per problem, naming the copy; empty when the record is as expected.
    """
    if record is None:
        return [f'{copy}: no completion record, so its load did not run to its end']
    return [
        f'{copy}: its load recorded {name} {record.get(name)!r}, not {value!r}'
        for name, value in expected.items()
        if record.get(name) != value
    ]


def verification_path(directory: Path, database: str) -> Path:
    """Return the file of the verification record of a PostgreSQL database.

    Parameters:
        directory: The dump directory.
        database: The database.

    Returns:
        ``verified/<database>.json`` in the dump directory.

    Raises:
        CopyError: If the database's name is not a plain word that can name a file.
    """
    if _FILE_NAME.fullmatch(database) is None:
        raise CopyError(
            f'database name {database!r}: the copy takes only letters, digits and underscores'
        )
    return directory / VERIFIED_DIR / f'{database}.json'


def forget_verifications(directory: Path, database: str | None = None) -> None:
    """Delete the verification records a load is about to make untrue.

    Parameters:
        directory: The dump directory.
        database: The PostgreSQL database being loaded, whose record alone is deleted;
            None for a MySQL reload, which every record depends on.
    """
    if database is not None:
        verification_path(directory, database).unlink(missing_ok=True)
        return
    folder = directory / VERIFIED_DIR
    if folder.is_dir():
        for path in folder.glob('*.json'):
            path.unlink()


def write_verification(directory: Path, database: str, record: dict[str, Any]) -> Path:
    """Write a database's verification record, whole or not at all.

    The record is written to a file beside it and renamed into place, so that a reader
    never finds a part of one; the partial file of a failed write is removed.

    Parameters:
        directory: The dump directory.
        database: The PostgreSQL database verified.
        record: The record.

    Returns:
        The file written.
    """
    path = verification_path(directory, database)
    path.parent.mkdir(exist_ok=True)
    partial = path.with_name(f'.{path.name}.partial')
    try:
        partial.write_text(json.dumps(record, indent=1, sort_keys=True) + '\n', encoding='utf-8')
        partial.replace(path)
    except OSError:
        partial.unlink(missing_ok=True)
        raise
    return path


@dataclass(frozen=True)
class VerifiedCopy:
    """A copy ``verify`` found exact, complete and unchanged since.

    Attributes:
        directory: The dump directory.
        source_schema: The MySQL schema that was dumped.
        reload_schema: The MySQL schema ``load-mysql`` filled.
        database: The PostgreSQL database verified.
        text_collation: The collation its text columns were given, or ``application``
            for a copy in the application layout.
        profile_path: The text profile the PostgreSQL copy was loaded and verified with.
        profile_sha256: That file's SHA-256 when it was verified, which it still had when
            the copy was read; a run that reads the profile checks its bytes against it.
        loads: The completion records of the copies verified, by copy (``reload``,
            ``postgresql``): a run checks the live copy it reads still holds its record.
        data_directory: The data directory of the PostgreSQL server the copy was
            verified on, which a run on PostgreSQL must be served by.
    """

    directory: Path
    source_schema: str
    reload_schema: str
    database: str
    text_collation: str
    profile_path: Path
    profile_sha256: str
    loads: dict[str, Any]
    data_directory: Path


def read_verified_copy(directory: Path, database: str) -> VerifiedCopy:
    """Return the verified copy of a dump in a PostgreSQL database, refusing any other.

    It connects to no server: the verification record says what ``verify`` found, the
    loads delete it before they change a copy, and the dump's fingerprint and the text
    profile's digest say whether the files changed since.

    Parameters:
        directory: The dump directory.
        database: The PostgreSQL database.

    Returns:
        The copy.

    Raises:
        CopyError: With the command to run, when the directory holds no verification of
            the database, the verification found a difference or names no server, or the
            dump or the text profile has changed since.
    """
    command = f'python -m benchmarks.brand_copy verify --dir {directory} --database {database}'
    path = verification_path(directory, database)
    if not path.exists():
        raise CopyError(f'{directory} holds no verification of database {database}: run {command}')
    record = json.loads(path.read_text(encoding='utf-8'))
    if len(record['mismatches']) > 0:
        raise CopyError(
            f'the verification of database {database} found {len(record["mismatches"])} '
            f'differences, the first: {record["mismatches"][0]}; reload the copies named, '
            f'then run {command}'
        )
    if 'data_directory' not in record:
        raise CopyError(
            f'the verification of database {database} names no PostgreSQL server it was '
            f'made on: run {command}'
        )
    definition = SchemaDefinition.load(directory)
    if record['dump'] != dump_fingerprint(directory, definition):
        raise CopyError(
            f'the dump in {directory} has changed since it was verified: reload both copies, '
            f'then run {command}'
        )
    profile = Path(record['profile_path'])
    if not profile.exists() or record['profile'] != file_digest(profile):
        raise CopyError(
            f'the text profile {record["profile_path"]} has changed since the copy was '
            f'verified: reload database {database}, then run {command}'
        )
    return VerifiedCopy(
        directory=directory,
        source_schema=record['source_schema'],
        reload_schema=record['reload_schema'],
        database=database,
        text_collation=record['text_collation'],
        profile_path=profile,
        profile_sha256=record['profile'],
        loads=record['loads'],
        data_directory=Path(record['data_directory']),
    )
