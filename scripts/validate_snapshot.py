#!/usr/bin/env python3
"""Validate an existing CCRS database against its provenance and source files."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import platform
import sqlite3
import sys
import zlib
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any

from ccrs_to_sqlite import __version__
from ccrs_to_sqlite.load import (
    CRASHES_SOURCE,
    INJURED_SOURCE,
    MAX_CSV_FIELD_SIZE,
    PARTIES_SOURCE,
    SourceKind,
    create_schema,
)
from ccrs_to_sqlite.open_record import open_source_file
from ccrs_to_sqlite.schema import (
    ALL_TABLES,
    FILE_LOAD_RECORD,
    ORPHAN_COUNT_RECORD,
    SCHEMA_VERSION,
    check_expected_headers,
    index_header_row,
)

PRIMARY_SOURCE_KINDS = (CRASHES_SOURCE, PARTIES_SOURCE, INJURED_SOURCE)
EXPECTED_CRASH_PARENT_ORPHANS = {"parties", "vehicles", "injured_witness_passengers"}
CSV_ERROR_SAMPLE_LIMIT = 10
FOREIGN_KEY_SAMPLE_LIMIT = 20


def validate_snapshot(
    database_path: Path,
    source_paths: tuple[Path, ...] = (),
    *,
    db_only: bool = False,
) -> dict[str, Any]:
    """Return a JSON-ready validation report for an existing database."""
    started_at = perf_counter()
    errors: list[str] = []
    sources: list[dict[str, Any]] = []

    if db_only and source_paths:
        errors.append("--db-only cannot be used with source files")
    if not db_only and not source_paths:
        errors.append("supply source files, or select explicit DB-only mode")
    if not database_path.is_file():
        errors.append(f"database does not exist or is not a file: {database_path}")

    duplicate_basenames = _duplicate_basenames(source_paths)
    if duplicate_basenames:
        errors.append(
            "source basenames are ambiguous because metadata stores basenames only: "
            + ", ".join(duplicate_basenames)
        )

    report: dict[str, Any] = {
        "verified_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "validation_elapsed_seconds": 0.0,
        "validation_mode": "db_only" if db_only else "database_and_sources",
        "validation_complete": False,
        "tool_version": __version__,
        "schema_version_expected": SCHEMA_VERSION,
        "machine": {
            "platform": platform.platform(),
            "architecture": platform.machine(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
        },
        "database": {"path": str(database_path.resolve()), "size_bytes": None},
        "sources": sources,
        "source_manifest": {"provided": len(source_paths), "complete": None},
        "table_counts": {},
        "metadata_file_loads": [],
        "foreign_key_check": {
            "expected_crash_parent_orphans": {"count": 0, "examples": []},
            "unexpected": {"count": 0, "examples": []},
        },
        "integrity_check": [],
        "errors": errors,
    }

    if database_path.is_file():
        report["database"]["size_bytes"] = database_path.stat().st_size
        try:
            _validate_database(database_path, report, errors)
        except sqlite3.Error as error:
            errors.append(f"could not inspect database: {error}")

    for source_path in source_paths:
        source_record: dict[str, Any] = {
            "path": str(source_path.resolve()),
            "basename": source_path.name,
        }
        try:
            if source_path.is_file():
                source_record.update(_fingerprint_source(source_path))
            source_record.update(_inspect_source(source_path))
        except (OSError, EOFError, UnicodeError, csv.Error, ValueError, zlib.error) as error:
            source_record["error"] = str(error)
            errors.append(f"source inspection failed for {source_path}: {error}")
        sources.append(source_record)

    if not db_only and database_path.is_file():
        _reconcile_sources(report, errors)

    report["validation_complete"] = not errors
    report["status"] = "passed" if not errors else "failed"
    report["validation_elapsed_seconds"] = round(perf_counter() - started_at, 3)
    report["verified_at_utc"] = datetime.now(UTC).isoformat(timespec="seconds")
    return report


def _validate_database(database_path: Path, report: dict[str, Any], errors: list[str]) -> None:
    database_uri = f"{database_path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(database_uri, uri=True)) as connection:
        _check_schema(connection, report, errors)
        _read_table_counts(connection, report)
        _read_metadata(connection, report, errors)
        _check_integrity(connection, report, errors)
        _check_foreign_keys(connection, report, errors)


def _check_schema(
    connection: sqlite3.Connection, report: dict[str, Any], errors: list[str]
) -> None:
    actual_version = connection.execute("PRAGMA user_version").fetchone()[0]
    report["schema_version_actual"] = actual_version
    if actual_version != SCHEMA_VERSION:
        errors.append(
            f"schema version mismatch: database has {actual_version}, expected {SCHEMA_VERSION}"
        )

    actual_tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    expected_tables = {table.name for table in ALL_TABLES}
    if actual_tables != expected_tables:
        errors.append(
            "schema table mismatch: "
            f"missing={sorted(expected_tables - actual_tables)}, "
            f"unexpected={sorted(actual_tables - expected_tables)}"
        )

    schema_errors: list[str] = []
    with closing(sqlite3.connect(":memory:")) as expected_connection:
        create_schema(expected_connection)
        expected_ddl = dict(
            expected_connection.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'table'")
        )
    actual_ddl = dict(
        connection.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'table'")
    )
    for table_name in sorted(expected_tables & actual_tables):
        if actual_ddl[table_name] != expected_ddl[table_name]:
            schema_errors.append(table_name)

    if schema_errors:
        errors.append("schema definition mismatch: " + ", ".join(schema_errors))


def _read_table_counts(connection: sqlite3.Connection, report: dict[str, Any]) -> None:
    existing = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    for table in ALL_TABLES:
        if table.name not in existing:
            continue
        report["table_counts"][table.name] = connection.execute(
            f'SELECT COUNT(*) FROM "{table.name}"'
        ).fetchone()[0]


def _read_metadata(
    connection: sqlite3.Connection, report: dict[str, Any], errors: list[str]
) -> None:
    if "metadata" not in report["table_counts"]:
        return

    records = connection.execute(
        "SELECT record_type, table_name, source_file, year_label, rows_read, rows_loaded, "
        "rows_skipped, orphan_rows, converter_version, loaded_at_utc "
        "FROM metadata ORDER BY table_name, source_file"
    ).fetchall()
    file_loads: list[dict[str, Any]] = []
    orphan_counts: list[dict[str, Any]] = []
    for record in records:
        keys = (
            "record_type",
            "table_name",
            "source_file",
            "year_label",
            "rows_read",
            "rows_loaded",
            "rows_skipped",
            "orphan_rows",
            "converter_version",
            "loaded_at_utc",
        )
        entry = dict(zip(keys, record, strict=True))
        if entry["record_type"] == FILE_LOAD_RECORD:
            file_loads.append(entry)
        elif entry["record_type"] == ORPHAN_COUNT_RECORD:
            orphan_counts.append(entry)
    report["metadata_file_loads"] = file_loads
    report["metadata_orphan_counts"] = orphan_counts

    for table_name in ("crashes", "parties", "injured_witness_passengers", "vehicles"):
        table_loads = [row for row in file_loads if row["table_name"] == table_name]
        if not table_loads:
            if report["table_counts"].get(table_name, 0) != 0:
                errors.append(f"metadata has no file_load rows for populated table {table_name}")
            continue
        valid_loads = []
        for row in table_loads:
            if not _has_valid_load_counts(row):
                errors.append(f"metadata row counts must be nonnegative integers for {table_name}")
                continue
            valid_loads.append(row)
            if table_name != "vehicles" and row["rows_read"] != (
                row["rows_loaded"] + row["rows_skipped"]
            ):
                errors.append(
                    f"metadata rows_read does not equal rows_loaded + rows_skipped "
                    f"for {row['source_file']} / {table_name}"
                )
        if len(valid_loads) != len(table_loads):
            continue
        loaded_total = sum(row["rows_loaded"] for row in valid_loads)
        actual_total = report["table_counts"].get(table_name)
        if actual_total is not None and loaded_total != actual_total:
            errors.append(
                f"metadata rows_loaded mismatch for {table_name}: "
                f"metadata={loaded_total}, table={actual_total}"
            )


def _check_integrity(
    connection: sqlite3.Connection, report: dict[str, Any], errors: list[str]
) -> None:
    results = [row[0] for row in connection.execute("PRAGMA integrity_check")]
    report["integrity_check"] = results
    if results != ["ok"]:
        errors.append("SQLite integrity_check did not return only 'ok'")


def _check_foreign_keys(
    connection: sqlite3.Connection, report: dict[str, Any], errors: list[str]
) -> None:
    expected_count = 0
    unexpected_count = 0
    expected_examples: list[dict[str, Any]] = []
    unexpected_examples: list[dict[str, Any]] = []
    for table_name, rowid, parent_table, foreign_key_id in connection.execute(
        "PRAGMA foreign_key_check"
    ):
        violation = {
            "table": table_name,
            "rowid": rowid,
            "parent_table": parent_table,
            "foreign_key_id": foreign_key_id,
        }
        if parent_table == "crashes" and table_name in EXPECTED_CRASH_PARENT_ORPHANS:
            expected_count += 1
            if len(expected_examples) < FOREIGN_KEY_SAMPLE_LIMIT:
                expected_examples.append(violation)
        else:
            unexpected_count += 1
            if len(unexpected_examples) < FOREIGN_KEY_SAMPLE_LIMIT:
                unexpected_examples.append(violation)
    report["foreign_key_check"] = {
        "expected_crash_parent_orphans": {
            "count": expected_count,
            "examples": expected_examples,
        },
        "unexpected": {"count": unexpected_count, "examples": unexpected_examples},
    }
    if unexpected_count:
        errors.append(f"foreign_key_check found {unexpected_count} unexpected violation(s)")


def _inspect_source(source_path: Path) -> dict[str, Any]:
    if not source_path.is_file():
        raise FileNotFoundError(f"source is not a file: {source_path}")

    source_kind: SourceKind | None = None
    data_record_count = 0
    width_mismatch_count = 0
    mismatch_examples: list[dict[str, int]] = []
    header_error: str | None = None
    with open_source_file(source_path) as source_file, _csv_field_size_limit():
        reader = csv.reader(source_file, strict=True)
        try:
            header = next(reader)
        except StopIteration:
            raise ValueError("source CSV is empty") from None
        header_positions = index_header_row(header, source_path.name)
        matching_kinds: list[SourceKind] = []
        for candidate in PRIMARY_SOURCE_KINDS:
            try:
                check_expected_headers(
                    header_positions, candidate.expected_headers, source_path.name
                )
            except ValueError:
                continue
            matching_kinds.append(candidate)
        if len(matching_kinds) != 1:
            header_error = "header does not match exactly one supported CCRS source type"
        else:
            source_kind = matching_kinds[0]

        for logical_record_number, row in enumerate(reader, start=2):
            data_record_count += 1
            if len(row) != len(header):
                width_mismatch_count += 1
                if len(mismatch_examples) < CSV_ERROR_SAMPLE_LIMIT:
                    mismatch_examples.append(
                        {"logical_record_number": logical_record_number, "field_count": len(row)}
                    )

    if header_error is not None:
        raise ValueError(header_error)

    assert source_kind is not None
    return {
        "source_table": source_kind.table.name,
        "header_valid": True,
        "csv_record_count": data_record_count,
        "row_width_diagnostics": {
            "expected_field_count": len(header),
            "mismatched_record_count": width_mismatch_count,
            "examples": mismatch_examples,
            "meaning": "CSV logical records; width checks do not prove converter validity",
        },
    }


def _fingerprint_source(source_path: Path) -> dict[str, Any]:
    source_stat = source_path.stat()
    digest = hashlib.sha256()
    with source_path.open("rb") as raw_source:
        for chunk in iter(lambda: raw_source.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "size_bytes": source_stat.st_size,
        "modified_at_utc": datetime.fromtimestamp(source_stat.st_mtime, tz=UTC).isoformat(
            timespec="seconds"
        ),
        "acquired_at_utc": None,
        "sha256": digest.hexdigest(),
    }


@contextmanager
def _csv_field_size_limit() -> Iterator[None]:
    previous_limit = csv.field_size_limit()
    csv.field_size_limit(MAX_CSV_FIELD_SIZE)
    try:
        yield
    finally:
        csv.field_size_limit(previous_limit)


def _reconcile_sources(report: dict[str, Any], errors: list[str]) -> None:
    metadata = report["metadata_file_loads"]
    primary_table_names = {kind.table.name for kind in PRIMARY_SOURCE_KINDS}
    primary_loads = [row for row in metadata if row["table_name"] in primary_table_names]
    metadata_names = {row["source_file"] for row in primary_loads}
    missing_metadata_basenames = sum(not row["source_file"] for row in primary_loads)
    metadata_name_counts = Counter(row["source_file"] for row in primary_loads)
    duplicate_metadata_names = sorted(
        name for name, count in metadata_name_counts.items() if name and count > 1
    )

    supplied_names = [source.get("basename") for source in report["sources"]]
    supplied_name_set = set(supplied_names)
    duplicate_supplied_names = sorted(
        name for name, count in Counter(supplied_names).items() if name and count > 1
    )
    missing_names = sorted(name for name in metadata_names - supplied_name_set if name)
    unrepresented = sorted(supplied_name_set - metadata_names)
    complete = (
        not missing_names
        and not unrepresented
        and not duplicate_metadata_names
        and not duplicate_supplied_names
        and not missing_metadata_basenames
        and all("error" not in source for source in report["sources"])
    )
    report["source_manifest"] = {
        "provided": len(report["sources"]),
        "loaded_primary_inputs": len(primary_loads),
        "complete": complete,
        "missing_loaded_inputs": missing_names,
        "unmatched_supplied_inputs": unrepresented,
        "duplicate_loaded_basenames": duplicate_metadata_names,
        "duplicate_supplied_basenames": duplicate_supplied_names,
        "loaded_inputs_without_basename": missing_metadata_basenames,
    }
    if missing_names:
        errors.append("source manifest omits loaded inputs: " + ", ".join(missing_names))
    if unrepresented:
        errors.append("supplied sources do not match loaded inputs: " + ", ".join(unrepresented))
    if duplicate_metadata_names:
        errors.append(
            "loaded inputs have ambiguous basenames across primary tables: "
            + ", ".join(duplicate_metadata_names)
        )
    if duplicate_supplied_names:
        errors.append(
            "supplied sources have ambiguous basenames: " + ", ".join(duplicate_supplied_names)
        )
    if missing_metadata_basenames:
        errors.append(
            f"{missing_metadata_basenames} loaded input metadata row(s) have no source basename"
        )

    metadata_by_key: dict[tuple[str | None, str], list[dict[str, Any]]] = defaultdict(list)
    for row in metadata:
        metadata_by_key[(row["source_file"], row["table_name"])].append(row)

    for source in report["sources"]:
        basename = source.get("basename")
        table_name = source.get("source_table")
        if not basename or not table_name:
            continue
        matching_loads = metadata_by_key.get((basename, table_name), [])
        if len(matching_loads) != 1:
            errors.append(
                f"expected one metadata row for {basename} / {table_name}, found {len(matching_loads)}"
            )
            continue
        primary_load = matching_loads[0]
        source["metadata_reconciliation"] = {
            "table_name": table_name,
            "csv_record_count": source["csv_record_count"],
            "metadata_rows_read": primary_load["rows_read"],
            "rows_skipped": primary_load["rows_skipped"],
        }
        if not _has_valid_load_counts(primary_load):
            continue
        if source["csv_record_count"] != primary_load["rows_read"]:
            errors.append(
                f"source row count mismatch for {basename}: "
                f"CSV={source['csv_record_count']}, metadata.rows_read={primary_load['rows_read']}"
            )
        if source["row_width_diagnostics"]["mismatched_record_count"] > (
            primary_load["rows_skipped"] or 0
        ):
            errors.append(
                f"source row-width mismatches exceed skipped rows for {basename}: "
                f"width_mismatches={source['row_width_diagnostics']['mismatched_record_count']}, "
                f"rows_skipped={primary_load['rows_skipped']}"
            )

        if table_name != "parties":
            continue
        vehicle_loads = metadata_by_key.get((basename, "vehicles"), [])
        if len(vehicle_loads) != 1:
            errors.append(
                f"expected one vehicles metadata row for {basename}, found {len(vehicle_loads)}"
            )
            continue
        vehicle_load = vehicle_loads[0]
        source["metadata_reconciliation"]["vehicles"] = {
            "rows_read": vehicle_load["rows_read"],
            "expected_rows_read_from_parties_loaded": primary_load["rows_loaded"],
            "rows_loaded": vehicle_load["rows_loaded"],
            "rows_skipped": vehicle_load["rows_skipped"],
        }
        if not _has_valid_load_counts(vehicle_load):
            continue
        if vehicle_load["rows_read"] != primary_load["rows_loaded"]:
            errors.append(f"vehicles metadata rows_read mismatch for {basename}")


def _has_valid_load_counts(row: dict[str, Any]) -> bool:
    return all(
        isinstance(row[field], int) and row[field] >= 0
        for field in ("rows_read", "rows_loaded", "rows_skipped")
    )


def _duplicate_basenames(paths: tuple[Path, ...]) -> list[str]:
    basename_counts = Counter(path.name for path in paths)
    return sorted(basename for basename, count in basename_counts.items() if count > 1)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Write JSON validation evidence for an existing CCRS SQLite snapshot."
    )
    parser.add_argument("database", type=Path, help="existing CCRS SQLite database")
    parser.add_argument(
        "--source",
        action="append",
        dest="source_paths",
        type=Path,
        default=[],
        help="source CSV or gzip file used to build the database; repeat for each input",
    )
    parser.add_argument(
        "--db-only",
        action="store_true",
        help="validate the database without source reconciliation; report is labeled DB-only",
    )
    parser.add_argument("--output", required=True, type=Path, help="JSON evidence output path")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    arguments = parser.parse_args(argv)
    _check_output_path(parser, arguments.output, arguments.database, arguments.source_paths)
    report = validate_snapshot(
        arguments.database,
        tuple(arguments.source_paths),
        db_only=arguments.db_only,
    )
    with arguments.output.open("x", encoding="utf-8") as report_file:
        report_file.write(json.dumps(report, indent=2) + "\n")
    return 0 if report["validation_complete"] else 1


def _check_output_path(
    parser: argparse.ArgumentParser,
    output_path: Path,
    database_path: Path,
    source_paths: list[Path],
) -> None:
    output_absolute = output_path.resolve()
    protected_paths = [database_path, *source_paths]
    if any(output_absolute == protected.resolve() for protected in protected_paths):
        parser.error("--output must not name the database or a source file")
    if output_path.exists():
        parser.error(f"--output already exists: {output_path}")


if __name__ == "__main__":
    sys.exit(main())
