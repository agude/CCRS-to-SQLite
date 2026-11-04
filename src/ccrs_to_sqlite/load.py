"""Reading CCRS source files into a SQLite database.

Everything here is shaped by the volume: eleven published years come to
roughly 15-20 million rows over 4-5 GB of CSV. `executemany` over batches,
one transaction per file, bulk-load PRAGMAs, and indexes built after the data
lands turn that into minutes rather than hours. These are the lessons
switrs-to-sqlite learned late; they are built in here from the start.

The failure policy is deliberate. A row the parser cannot make sense of is
skipped with a warning and counted, because aborting a twenty-minute load at
row 151,092 is hostile when the measured rate is one bad row in 19 million
-- that row, in fact, is the only one in every published year.
A duplicate primary key is fatal, because it means two source files disagree
and silently picking one hides the corruption.
"""

from __future__ import annotations

import csv
import re
import sqlite3
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from ccrs_to_sqlite import __version__
from ccrs_to_sqlite.converters import ISO_DATETIME_FORMAT, split_code_and_detail
from ccrs_to_sqlite.open_record import ParseErrorMode, open_source_file
from ccrs_to_sqlite.schema import (
    ALL_TABLES,
    CRASHES,
    CRASHES_SOURCE_HEADERS,
    FILE_LOAD_RECORD,
    INJURED_SOURCE_HEADERS,
    INJURED_WITNESS_PASSENGERS,
    METADATA,
    MULTI_VALUED_COLUMNS,
    ORPHAN_COUNT_RECORD,
    PARTIES,
    PARTIES_SOURCE_HEADERS,
    SCHEMA_VERSION,
    VEHICLES,
    MultiValuedColumn,
    SQLiteValue,
    Table,
    check_expected_headers,
    column_positions,
    convert_row,
    index_header_row,
    multi_valued_for,
)
from ccrs_to_sqlite.vehicles import VehiclePlan, plan_vehicles, vehicle_rows

# Rows per executemany call. Large enough that the per-call overhead
# disappears, small enough that a batch stays a few tens of megabytes.
BATCH_SIZE = 50_000

# How often to say something while a multi-hundred-thousand-row file loads.
PROGRESS_INTERVAL = 100_000

# SQLite's compiled-in parameter ceiling is 32,766 on current versions and 999
# on older ones. Existence probes stay under the smaller figure so they work
# against whatever sqlite3 the interpreter was built with.
MAX_QUERY_PARAMETERS = 900

# csv caps a single field at 128 KiB by default. Narrative and sketch columns
# are free text controlled by CHP, so the cap is lifted well past anything a
# report should contain while still refusing to buffer a runaway file.
MAX_CSV_FIELD_SIZE = 16 * 1024 * 1024

BULK_LOAD_PRAGMAS = (
    # No rollback journal: the database is built in a temporary file that is
    # deleted on failure, so there is nothing to roll back to.
    "PRAGMA journal_mode = OFF",
    "PRAGMA synchronous = OFF",
    "PRAGMA cache_size = -262144",
    "PRAGMA temp_store = MEMORY",
)


@dataclass(frozen=True)
class SourceKind:
    """One of the three files the dataset publishes per year."""

    name: str
    table: Table
    expected_headers: frozenset[str]
    # Only parties rows carry inline vehicles to lift into their own table.
    splits_vehicles: bool = False

    @property
    def multi_valued(self) -> tuple[MultiValuedColumn, ...]:
        """The list-valued columns lifted out of this file's table."""
        return multi_valued_for(self.table)


CRASHES_SOURCE = SourceKind("crashes", CRASHES, CRASHES_SOURCE_HEADERS)
PARTIES_SOURCE = SourceKind("parties", PARTIES, PARTIES_SOURCE_HEADERS, splits_vehicles=True)
INJURED_SOURCE = SourceKind(
    "injuredwitnesspassengers",
    INJURED_WITNESS_PASSENGERS,
    INJURED_SOURCE_HEADERS,
)

SOURCE_KINDS = (CRASHES_SOURCE, PARTIES_SOURCE, INJURED_SOURCE)

# Tables whose collision_id may point at a crash in another year's file.
ORPHAN_CHECKED_TABLES = (PARTIES, VEHICLES, INJURED_WITNESS_PASSENGERS)


# The dataset names its files `crashes_2025.csv`, so the year is the tail of
# the stem. Anything else is unlabelled rather than an error: a renamed file
# still loads, it just says less about itself in the metadata.
_YEAR_SUFFIX = re.compile(r"_(\d{4})$")


def year_label_from(path: Path) -> str | None:
    """Return the four-digit year a source filename ends with, if it has one."""
    stem = path.name.split(".")[0]
    match = _YEAR_SUFFIX.search(stem)
    return match.group(1) if match else None


class DuplicatePrimaryKeyError(Exception):
    """Two source files supplied the same primary key."""


@dataclass
class LoadReport:
    """What happened while one source file was read."""

    source_file: str
    table_name: str
    rows_read: int = 0
    rows_loaded: int = 0
    rows_skipped: int = 0
    # Whether this file also fed the vehicles table. Recorded rather than
    # inferred from the counts below, so a parties file that happened to
    # produce no vehicles still says so in the metadata.
    splits_vehicles: bool = False
    # Vehicle rows written. One loaded parties row yields zero, one or two.
    vehicles_loaded: int = 0
    # Rows kept whose inline vehicle columns could not be converted.
    vehicles_skipped: int = 0
    # Junction rows written, keyed by table name. A source row contributes one
    # per value in its list-valued columns, so usually one and often none.
    junction_loaded: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class LoadedKeyRange:
    """The span of primary keys one source file contributed."""

    source_file: str
    smallest: int
    largest: int

    def contains(self, key: int) -> bool:
        return self.smallest <= key <= self.largest


class PrimaryKeyGuard:
    """Refuses a primary key the table has already been given.

    The dataset publishes only the latest version of each report, so a
    repeated id means two snapshots were loaded together --- whether they
    arrived as two files or as one file holding both. That is corruption
    rather than a merge, so it stops the load.

    Left to SQLite the same collision surfaces as a bare `UNIQUE constraint
    failed`, naming neither the file nor what it implies. Catching it here is
    what buys the explanation in `_describe_duplicate`.
    """

    def __init__(self, table: Table) -> None:
        # A single INTEGER primary key is SQLite's rowid, which is what makes
        # the probe below a cheap B-tree search. A composite key would need a
        # different query and no table here has one.
        if table.rowid_alias is None:
            raise ValueError(f"{table.name} has no single-column primary key to guard")

        self.table = table
        self.primary_key = table.rowid_alias
        self._key_index = table.column_names.index(self.primary_key)
        self._loaded_ranges: list[LoadedKeyRange] = []
        self._smallest_seen: int | None = None
        self._largest_seen: int | None = None
        self._wrote_a_batch = False

    def check_batch(
        self,
        connection: sqlite3.Connection,
        rows: Sequence[Sequence[SQLiteValue]],
        source_file: str,
    ) -> None:
        """Fail if any key in the batch is already taken. Records the batch either way."""
        keys = [self._key_of(row) for row in rows]
        self._fail_on_repeat_within_batch(keys, source_file)

        # Nothing to probe against until some batch has landed, so the common
        # case --- the first batch of the first file --- costs one set build
        # and no queries.
        if self._loaded_ranges or self._wrote_a_batch:
            self._fail_on_existing_key(connection, keys, source_file)

        for key in keys:
            self._smallest_seen = (
                key if self._smallest_seen is None else min(self._smallest_seen, key)
            )
            self._largest_seen = key if self._largest_seen is None else max(self._largest_seen, key)

        self._wrote_a_batch = True

    def finish_file(self, source_file: str) -> None:
        """Close out a file, remembering the key span it contributed."""
        self._wrote_a_batch = False
        if self._smallest_seen is None or self._largest_seen is None:
            return

        self._loaded_ranges.append(
            LoadedKeyRange(source_file, self._smallest_seen, self._largest_seen)
        )
        self._smallest_seen = None
        self._largest_seen = None

    def _key_of(self, row: Sequence[SQLiteValue]) -> int:
        key = row[self._key_index]
        if not isinstance(key, int):
            # The loader rejects a row whose primary key converted to None, and
            # the column is INTEGER, so reaching this means the guard is
            # indexing the wrong column rather than anything the data can do.
            raise TypeError(f"{self.table.name}.{self.primary_key} is {key!r}, not an integer")

        return key

    def _fail_on_repeat_within_batch(self, keys: Sequence[int], source_file: str) -> None:
        seen: set[int] = set()
        for key in keys:
            if key in seen:
                raise DuplicatePrimaryKeyError(self._describe_duplicate(key, source_file))

            seen.add(key)

    def _fail_on_existing_key(
        self,
        connection: sqlite3.Connection,
        keys: Sequence[int],
        source_file: str,
    ) -> None:
        for chunk in _chunked(keys, MAX_QUERY_PARAMETERS):
            placeholders = ", ".join("?" for _ in chunk)
            found = connection.execute(
                f"SELECT {self.primary_key} FROM {self.table.name} "
                f"WHERE {self.primary_key} IN ({placeholders}) LIMIT 1",
                chunk,
            ).fetchone()
            if found is not None:
                raise DuplicatePrimaryKeyError(self._describe_duplicate(found[0], source_file))

    def _describe_duplicate(self, key: int, source_file: str) -> str:
        earlier = [loaded.source_file for loaded in self._loaded_ranges if loaded.contains(key)]
        if not earlier:
            earlier = [loaded.source_file for loaded in self._loaded_ranges]

        if not earlier:
            return (
                f"{self.table.name}.{self.primary_key} {key} appears more than once in "
                f"{source_file}. The dataset publishes one row per id, so this means the "
                f"file holds two snapshots of the same data concatenated together."
            )

        return (
            f"{self.table.name}.{self.primary_key} {key} appears in {source_file} "
            f"and in {', '.join(earlier)}. The dataset is partitioned by year, so "
            f"this means two snapshots of the same data were loaded together."
        )


# STRICT tables arrived in SQLite 3.37.0. An older library rejects the table
# option with a syntax error that does not name the cause.
MIN_SQLITE_VERSION_FOR_STRICT = (3, 37, 0)


def create_schema(connection: sqlite3.Connection) -> None:
    """Create every table. Indexes are deliberately left until after loading."""
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION_FOR_STRICT:
        raise sqlite3.NotSupportedError(
            f"SQLite {sqlite3.sqlite_version} is too old: the STRICT tables need 3.37.0 or newer"
        )

    for table in ALL_TABLES:
        connection.execute(table.create_table_sql())

    # Answers "does this file's shape match what my queries expect", which is
    # a different question from metadata.converter_version -- that records the
    # tool, and the tool changes for reasons that leave the schema alone.
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def apply_bulk_load_pragmas(connection: sqlite3.Connection) -> None:
    """Trade durability for speed while building a throwaway file."""
    for pragma in BULK_LOAD_PRAGMAS:
        connection.execute(pragma)


def create_indexes(connection: sqlite3.Connection, progress: TextIO | None = None) -> None:
    """Build the indexes, after the data is in place rather than during the load."""
    progress = _default_progress(progress)
    for table in ALL_TABLES:
        for statement in table.create_index_sql():
            print(f"indexing: {statement}", file=progress)
            connection.execute(statement)


def load_source_file(
    connection: sqlite3.Connection,
    path: Path,
    kind: SourceKind,
    *,
    strict: bool = False,
    parse_error: ParseErrorMode = "strict",
    guard: PrimaryKeyGuard | None = None,
    progress: TextIO | None = None,
    batch_size: int = BATCH_SIZE,
) -> LoadReport:
    """Read one source file into its table, returning what happened.

    `batch_size` exists so tests can drive the flush-and-probe path that
    otherwise only runs past fifty thousand rows.
    """
    progress = _default_progress(progress)
    report = LoadReport(
        source_file=path.name,
        table_name=kind.table.name,
        splits_vehicles=kind.splits_vehicles,
    )
    print(f"{path.name}: reading into {kind.table.name}", file=progress)

    with open_source_file(path, parse_error) as source_file, _relaxed_field_size_limit():
        reader = csv.reader(source_file, strict=True)
        plan = _plan_source_file(reader, kind, path.name)
        batches = _Batches(connection, kind, guard, path.name, batch_size)

        # A short *final* row is the signature of a truncated download, not of
        # malformed data: the file stops mid-record. Tracked per row and
        # cleared by the next one, so after the loop it is set only if the
        # last row was short. A row with too many fields is the opposite case
        # --- an unquoted comma in free text --- and is left alone.
        short_final_row: tuple[int, int] | None = None

        for row in _read_rows(reader, path.name):
            report.rows_read += 1
            short_final_row = (reader.line_num, len(row)) if len(row) < plan.field_count else None
            try:
                converted = plan.convert(row)
            except ValueError as error:
                report.rows_skipped += 1
                _warn_skipped_row(path, reader.line_num, error, strict, progress)
                continue

            if converted.vehicle_error is not None:
                report.vehicles_skipped += 1
                _warn_skipped_vehicles(
                    path, reader.line_num, converted.vehicle_error, strict, progress
                )

            batches.add(converted.values, converted.vehicles, converted.junctions)
            report.rows_loaded += 1
            report.vehicles_loaded += len(converted.vehicles)
            for table_name, junction in converted.junctions.items():
                report.junction_loaded[table_name] = report.junction_loaded.get(
                    table_name, 0
                ) + len(junction)
            if report.rows_read % PROGRESS_INTERVAL == 0:
                print(f"{path.name}: {report.rows_read:,} rows", file=progress)

        batches.flush()
        if short_final_row is not None:
            _warn_file_ends_mid_row(path, plan.field_count, short_final_row, progress)

    if guard is not None:
        guard.finish_file(path.name)

    summary = f"{path.name}: {report.rows_loaded:,} rows loaded, {report.rows_skipped:,} skipped"
    if report.vehicles_skipped:
        summary += f", {report.vehicles_skipped:,} kept without their vehicles"
    print(summary, file=progress)
    return report


def count_orphans(connection: sqlite3.Connection, table: Table) -> int:
    """Count rows whose collision_id matches no crash.

    Not an error. A report that straddles a year boundary lands its parties in
    one file and its crash in another. Loading every published year leaves
    0.035% of parties and 0.039% of injured/witness/passenger rows orphaned;
    a single year strands more, since both sides of a boundary are missing.
    Enforced foreign keys would reject them; counting them says how much of
    the picture is missing.

    A sharp rise here is worth investigating rather than accepting: an
    incomplete crashes file orphans every party belonging to the crashes it
    is missing, which is how a truncated download was caught.
    """
    statement = (
        f"SELECT COUNT(*) FROM {table.name} "
        f"WHERE collision_id IS NOT NULL "
        f"AND collision_id NOT IN (SELECT collision_id FROM {CRASHES.name})"
    )
    count: int = connection.execute(statement).fetchone()[0]
    return count


def record_file_load(
    connection: sqlite3.Connection,
    report: LoadReport,
    year_label: str | None = None,
) -> None:
    """Log one source file's load in the metadata table, once per table it filled.

    A parties file fills two tables, so it logs two rows. Without the second
    one the provenance log never mentions `vehicles` at all, and the count of
    parties kept without their vehicles --- printed to stderr and otherwise
    thrown away --- survives nowhere in the database it describes.

    On that second row `rows_read` counts parties rows rather than vehicle
    rows, because vehicles are never read: they are derived from the parties
    rows that converted, one of which can yield two vehicles or none.
    """
    _record_metadata(
        connection,
        record_type=FILE_LOAD_RECORD,
        source_file=report.source_file,
        table_name=report.table_name,
        year_label=year_label,
        rows_read=report.rows_read,
        rows_loaded=report.rows_loaded,
        rows_skipped=report.rows_skipped,
    )
    # Every junction table this file fed, named whether or not it received
    # anything, for the same reason vehicles is: silence in the log would be
    # indistinguishable from a table that was never filled.
    for column in MULTI_VALUED_COLUMNS:
        if column.parent.name != report.table_name:
            continue

        _record_metadata(
            connection,
            record_type=FILE_LOAD_RECORD,
            source_file=report.source_file,
            table_name=column.table.name,
            year_label=year_label,
            rows_read=report.rows_loaded,
            rows_loaded=report.junction_loaded.get(column.table.name, 0),
            rows_skipped=0,
        )

    if not report.splits_vehicles:
        return

    _record_metadata(
        connection,
        record_type=FILE_LOAD_RECORD,
        source_file=report.source_file,
        table_name=VEHICLES.name,
        year_label=year_label,
        rows_read=report.rows_loaded,
        rows_loaded=report.vehicles_loaded,
        rows_skipped=report.vehicles_skipped,
    )


def record_orphan_count(connection: sqlite3.Connection, table: Table, orphan_rows: int) -> None:
    """Log one table's orphan count in the metadata table.

    Orphans are a property of the finished database rather than of any one
    file --- a party is orphaned only because no file supplied its crash ---
    so this is its own kind of entry, with no source file attached.
    """
    _record_metadata(
        connection,
        record_type=ORPHAN_COUNT_RECORD,
        table_name=table.name,
        orphan_rows=orphan_rows,
    )


def _record_metadata(
    connection: sqlite3.Connection,
    *,
    record_type: str,
    table_name: str,
    source_file: str | None = None,
    year_label: str | None = None,
    rows_read: int | None = None,
    rows_loaded: int | None = None,
    rows_skipped: int | None = None,
    orphan_rows: int | None = None,
) -> None:
    entry: dict[str, SQLiteValue] = {
        "record_type": record_type,
        "table_name": table_name,
        "source_file": source_file,
        "year_label": year_label,
        "rows_read": rows_read,
        "rows_loaded": rows_loaded,
        "rows_skipped": rows_skipped,
        "orphan_rows": orphan_rows,
        "converter_version": __version__,
        "loaded_at_utc": datetime.now(tz=UTC).strftime(ISO_DATETIME_FORMAT),
    }
    connection.execute(METADATA.insert_sql(), [entry[name] for name in METADATA.column_names])


@dataclass(frozen=True)
class JunctionPlan:
    """Where a list-valued column's key and value sit on a converted row."""

    column: MultiValuedColumn
    key_index: int
    value_index: int


def plan_junctions(table: Table) -> tuple[JunctionPlan, ...]:
    """Resolve each of a table's list-valued columns to positions, once per file."""
    names = table.column_names
    return tuple(
        JunctionPlan(
            column=column,
            key_index=names.index(column.parent_key),
            value_index=names.index(column.source_column),
        )
        for column in multi_valued_for(table)
    )


def junction_rows(
    plans: Sequence[JunctionPlan],
    values: Sequence[SQLiteValue],
) -> dict[str, list[list[SQLiteValue]]]:
    """Lift one converted row's list-valued columns into junction rows.

    Derived from the converted values rather than the raw cells, so the
    stripping and the empty-is-NULL rule are already applied and cannot drift
    from what the parent column stores.

    Nothing here can fail: these are string splits of a value that already
    converted. That is why there is no error path to match the vehicles one.

    Identical values within one cell collapse, the way a road condition
    repeated on both sides of its separator does. A cell naming two *different*
    statutes for one factor would instead collide on the junction table's
    primary key --- no published row does, and inventing a rule for it would
    be guessing at data that does not exist.
    """
    rows: dict[str, list[list[SQLiteValue]]] = {}
    for plan in plans:
        key = values[plan.key_index]
        listed = values[plan.value_index]
        if key is None or listed is None:
            continue

        made: list[list[SQLiteValue]] = []
        for part in str(listed).split(plan.column.separator):
            atom = part.strip()
            if not atom:
                continue

            if plan.column.splits_detail:
                code, detail = split_code_and_detail(atom)
                candidate: list[SQLiteValue] = [key, code, detail]
            else:
                candidate = [key, atom]

            if candidate not in made:
                made.append(candidate)

        if made:
            rows[plan.column.table.name] = made

    return rows


@dataclass(frozen=True)
class _ConvertedRow:
    """One source row turned into rows to insert, plus whatever went wrong."""

    values: list[SQLiteValue]
    vehicles: list[list[SQLiteValue]]
    vehicle_error: ValueError | None = None
    junctions: dict[str, list[list[SQLiteValue]]] = field(default_factory=dict)


@dataclass
class _SourceFilePlan:
    """The per-file setup that makes per-row work plain indexing."""

    kind: SourceKind
    field_count: int
    positions: tuple[tuple[int, ...], ...]
    primary_key_name: str | None
    primary_key_index: int | None
    vehicle_plan: VehiclePlan | None
    junction_plans: tuple[JunctionPlan, ...] = ()

    def convert(self, row: Sequence[str]) -> _ConvertedRow:
        """Convert one raw row, raising ValueError if the row itself cannot be used.

        A failure in the inline vehicle columns is returned rather than
        raised. Those columns describe the vehicle, not the party, and losing
        a driver's age, fault, sobriety and speed limit because a trailer's
        model year was unparseable is a much bigger loss than the vehicle.
        """
        if len(row) != self.field_count:
            raise ValueError(f"row has {len(row)} fields, expected {self.field_count}")

        values = convert_row(self.kind.table, row, self.positions)
        if self.primary_key_index is not None and values[self.primary_key_index] is None:
            raise ValueError(f"{self.kind.table.name}.{self.primary_key_name} is empty")

        junctions = junction_rows(self.junction_plans, values)

        if self.vehicle_plan is None:
            return _ConvertedRow(values, [], junctions=junctions)

        try:
            return _ConvertedRow(values, vehicle_rows(self.vehicle_plan, row), junctions=junctions)
        except ValueError as error:
            return _ConvertedRow(values, [], vehicle_error=error, junctions=junctions)


def _plan_source_file(
    reader: Iterator[list[str]],
    kind: SourceKind,
    source_name: str,
) -> _SourceFilePlan:
    header_row = next(reader, None)
    if header_row is None:
        raise ValueError(f"{source_name}: the file is empty")

    header_positions = index_header_row(header_row, source_name)
    check_expected_headers(header_positions, kind.expected_headers, source_name)

    primary_key = kind.table.rowid_alias
    return _SourceFilePlan(
        kind=kind,
        field_count=len(header_row),
        positions=column_positions(kind.table, header_positions),
        primary_key_name=primary_key,
        primary_key_index=(
            kind.table.column_names.index(primary_key) if primary_key is not None else None
        ),
        vehicle_plan=plan_vehicles(header_positions) if kind.splits_vehicles else None,
        junction_plans=plan_junctions(kind.table),
    )


@dataclass
class _Batches:
    """Accumulates converted rows and writes them out in bulk."""

    connection: sqlite3.Connection
    kind: SourceKind
    guard: PrimaryKeyGuard | None
    source_file: str
    batch_size: int = BATCH_SIZE
    table_rows: list[list[SQLiteValue]] = field(default_factory=list)
    vehicle_rows: list[list[SQLiteValue]] = field(default_factory=list)
    junction_rows: dict[str, list[list[SQLiteValue]]] = field(default_factory=dict)

    def add(
        self,
        table_values: list[SQLiteValue],
        vehicles: list[list[SQLiteValue]],
        junctions: dict[str, list[list[SQLiteValue]]],
    ) -> None:
        self.table_rows.append(table_values)
        self.vehicle_rows.extend(vehicles)
        for table_name, rows in junctions.items():
            self.junction_rows.setdefault(table_name, []).extend(rows)
        if len(self.table_rows) >= self.batch_size:
            self.flush()

    def flush(self) -> None:
        if self.table_rows:
            if self.guard is not None:
                self.guard.check_batch(self.connection, self.table_rows, self.source_file)

            self.connection.executemany(self.kind.table.insert_sql(), self.table_rows)
            self.table_rows.clear()

        if self.vehicle_rows:
            self.connection.executemany(VEHICLES.insert_sql(), self.vehicle_rows)
            self.vehicle_rows.clear()

        # The parent rows went in first, so a junction row can never reference
        # a parent this batch has not yet written.
        for column in self.kind.multi_valued:
            rows = self.junction_rows.get(column.table.name)
            if rows:
                self.connection.executemany(column.table.insert_sql(), rows)
                rows.clear()


def _warn_skipped_row(
    path: Path,
    line_number: int,
    error: Exception,
    strict: bool,
    progress: TextIO,
) -> None:
    message = f"{path.name}:{line_number}: {error}"
    if strict:
        raise ValueError(message) from None

    print(f"warning: skipping row, {message}", file=progress)


def _warn_file_ends_mid_row(
    path: Path,
    expected_fields: int,
    short_final_row: tuple[int, int],
    progress: TextIO,
) -> None:
    """Say that a file looks truncated rather than merely malformed.

    Without this the only trace is one skipped row among however many the load
    reports, indistinguishable from the one-in-19-million ragged row the source
    genuinely contains. A truncated file is far more damaging than that: it
    loads cleanly, exits zero, and quietly drops every row past the cut, which
    then orphans every child row pointing at them. A 24% short crashes file
    inflated the measured orphan rate thirty-five fold and looked like a
    property of the data until the row counts were checked against the source.
    """
    line_number, field_count = short_final_row
    print(
        f"warning: {path.name} ends mid-row --- line {line_number} has {field_count} of "
        f"{expected_fields} fields. That usually means the file is an incomplete "
        f"download rather than malformed data. Check its size against the source "
        f"before trusting this load.",
        file=progress,
    )


def _warn_skipped_vehicles(
    path: Path,
    line_number: int,
    error: ValueError,
    strict: bool,
    progress: TextIO,
) -> None:
    message = f"{path.name}:{line_number}: {error}"
    if strict:
        raise ValueError(message) from None

    print(f"warning: keeping the party but dropping its vehicles, {message}", file=progress)


def _read_rows(reader: Iterator[list[str]], source_name: str) -> Iterator[list[str]]:
    """Yield rows, turning a csv parse failure into a located, catchable error.

    Unlike a ragged row this is not recoverable: the parser gives up partway
    through a row, so where it would resume is anyone's guess. It stops the
    load, but as a message naming the file and line rather than as a bare
    traceback out of the middle of a twenty-minute run.
    """
    while True:
        try:
            row = next(reader)
        except StopIteration:
            return
        except csv.Error as error:
            line_number = getattr(reader, "line_num", 0)
            raise ValueError(f"{source_name}:{line_number}: {error}") from None

        yield row


@contextmanager
def _relaxed_field_size_limit() -> Iterator[None]:
    """Lift csv's 128 KiB field cap for the duration of one read.

    A free-text column CHP controls can exceed it, and the resulting
    `csv.Error` is not a ValueError, so it used to escape both the row skipper
    and the CLI as a bare traceback. The limit is process-global, hence
    restoring it: a library has no business changing it for everyone else.
    """
    previous = csv.field_size_limit()
    csv.field_size_limit(MAX_CSV_FIELD_SIZE)
    try:
        yield
    finally:
        csv.field_size_limit(previous)


def _default_progress(progress: TextIO | None) -> TextIO:
    """Resolve the progress stream at call time.

    Reading sys.stderr in a default argument would freeze whatever it was at
    import, which breaks anything that replaces the stream afterwards.
    """
    return sys.stderr if progress is None else progress


def _chunked(values: Sequence[SQLiteValue], size: int) -> Iterator[Sequence[SQLiteValue]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]
