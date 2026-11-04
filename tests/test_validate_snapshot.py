import csv
import gzip
import sqlite3
from contextlib import closing
from pathlib import Path

from ccrs_to_sqlite.load import create_schema
from ccrs_to_sqlite.schema import (
    CRASHES,
    CRASHES_SOURCE_HEADERS,
    METADATA,
    PARTIES,
    PARTIES_SOURCE_HEADERS,
    SCHEMA_VERSION,
)
from scripts.validate_snapshot import main, validate_snapshot


def _make_database(
    path: Path,
    *,
    schema_version: int = SCHEMA_VERSION,
    rows_read: int = 1,
    rows_loaded: int = 1,
    rows_skipped: int = 0,
) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        create_schema(connection)
        connection.execute(f"PRAGMA user_version = {schema_version}")
        values: dict[str, int | str | None] = {column.name: None for column in CRASHES.columns}
        values["collision_id"] = 101
        connection.execute(CRASHES.insert_sql(), [values[name] for name in CRASHES.column_names])
        metadata_values = {
            "record_type": "file_load",
            "table_name": "crashes",
            "source_file": "crashes_2025.csv",
            "year_label": "2025",
            "rows_read": rows_read,
            "rows_loaded": rows_loaded,
            "rows_skipped": rows_skipped,
            "orphan_rows": None,
            "converter_version": "0.1.0",
            "loaded_at_utc": "2026-01-01 00:00:00",
        }
        connection.execute(
            METADATA.insert_sql(), [metadata_values[name] for name in METADATA.column_names]
        )


def _write_crash_source(path: Path, rows: list[list[str]] | None = None) -> None:
    headers = sorted(CRASHES_SOURCE_HEADERS)
    row = [""] * len(headers)
    row[headers.index("collision id")] = "101"
    with path.open("w", encoding="utf-8", newline="") as source_file:
        writer = csv.writer(source_file)
        writer.writerow(headers)
        writer.writerows([row] if rows is None else rows)


def _write_parties_source(path: Path) -> None:
    headers = sorted(PARTIES_SOURCE_HEADERS)
    row = [""] * len(headers)
    row[headers.index("partyid")] = "201"
    row[headers.index("collisionid")] = "101"
    with path.open("w", encoding="utf-8", newline="") as source_file:
        writer = csv.writer(source_file)
        writer.writerow(headers)
        writer.writerow(row)


def _insert_file_load(
    connection: sqlite3.Connection,
    table_name: str,
    source_file: str,
    *,
    rows_read: int | None,
    rows_loaded: int,
) -> None:
    values = {
        "record_type": "file_load",
        "table_name": table_name,
        "source_file": source_file,
        "year_label": "2025",
        "rows_read": rows_read,
        "rows_loaded": rows_loaded,
        "rows_skipped": 0,
        "orphan_rows": None,
        "converter_version": "0.1.0",
        "loaded_at_utc": "2026-01-01 00:00:00",
    }
    connection.execute(METADATA.insert_sql(), [values[name] for name in METADATA.column_names])


def test_validates_database_and_reconciles_source(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    source = tmp_path / "crashes_2025.csv"
    _make_database(database)
    _write_crash_source(source)

    report = validate_snapshot(database, (source,))

    assert report["status"] == "passed"
    assert report["validation_mode"] == "database_and_sources"
    assert report["schema_version_actual"] == SCHEMA_VERSION
    assert report["table_counts"]["crashes"] == 1
    assert report["sources"][0]["csv_record_count"] == 1
    assert report["sources"][0]["sha256"]
    assert report["source_manifest"]["complete"] is True


def test_reports_width_diagnostics_without_treating_them_as_converter_proof(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    source = tmp_path / "crashes_2025.csv"
    _make_database(database, rows_read=2, rows_loaded=1, rows_skipped=1)
    headers = sorted(CRASHES_SOURCE_HEADERS)
    valid_row = [""] * len(headers)
    valid_row[headers.index("collision id")] = "101"
    skipped_row = [""] * (len(headers) + 1)
    skipped_row[headers.index("collision id")] = "invalid"
    _write_crash_source(source, rows=[valid_row, skipped_row])

    report = validate_snapshot(database, (source,))

    assert report["status"] == "passed"
    diagnostics = report["sources"][0]["row_width_diagnostics"]
    assert diagnostics["mismatched_record_count"] == 1
    assert "do not prove converter validity" in diagnostics["meaning"]


def test_width_mismatch_not_accounted_as_skipped_row_fails(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    source = tmp_path / "crashes_2025.csv"
    _make_database(database)
    _write_crash_source(source, rows=[["101"]])

    report = validate_snapshot(database, (source,))

    assert report["status"] == "failed"
    assert any("row-width mismatches exceed skipped rows" in error for error in report["errors"])


def test_source_field_size_limit_matches_loader_and_is_restored(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    source = tmp_path / "crashes_2025.csv"
    _make_database(database)
    headers = sorted(CRASHES_SOURCE_HEADERS)
    row = [""] * len(headers)
    row[headers.index("collision id")] = "101"
    row[0] = "x" * 200_000
    with source.open("w", encoding="utf-8", newline="") as source_file:
        writer = csv.writer(source_file)
        writer.writerow(headers)
        writer.writerow(row)
    original_field_limit = csv.field_size_limit()

    report = validate_snapshot(database, (source,))

    assert report["status"] == "passed"
    assert csv.field_size_limit() == original_field_limit


def test_source_row_count_mismatch_fails(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    source = tmp_path / "crashes_2025.csv"
    _make_database(database, rows_read=2)
    _write_crash_source(source)

    report = validate_snapshot(database, (source,))

    assert report["status"] == "failed"
    assert any("source row count mismatch" in error for error in report["errors"])


def test_reconciles_party_rows_to_vehicle_metadata_without_equating_row_counts(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    crash_source = tmp_path / "crashes_2025.csv"
    party_source = tmp_path / "parties_2025.csv"
    _make_database(database)
    _write_crash_source(crash_source)
    _write_parties_source(party_source)
    with closing(sqlite3.connect(database)) as connection, connection:
        party_values: dict[str, int | str | None] = {
            column.name: None for column in PARTIES.columns
        }
        party_values.update({"party_id": 201, "collision_id": 101})
        connection.execute(
            PARTIES.insert_sql(), [party_values[name] for name in PARTIES.column_names]
        )
        _insert_file_load(connection, "parties", "parties_2025.csv", rows_read=1, rows_loaded=1)
        _insert_file_load(connection, "vehicles", "parties_2025.csv", rows_read=1, rows_loaded=0)

    report = validate_snapshot(database, (crash_source, party_source))

    assert report["status"] == "passed"
    party_report = next(
        source for source in report["sources"] if source["source_table"] == "parties"
    )
    assert party_report["metadata_reconciliation"]["vehicles"]["rows_read"] == 1
    assert party_report["metadata_reconciliation"]["vehicles"]["rows_loaded"] == 0


def test_duplicate_source_basenames_are_rejected_as_ambiguous(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    first = tmp_path / "one" / "crashes_2025.csv"
    second = tmp_path / "two" / "crashes_2025.csv"
    first.parent.mkdir()
    second.parent.mkdir()
    _make_database(database)
    _write_crash_source(first)
    _write_crash_source(second)

    report = validate_snapshot(database, (first, second))

    assert report["status"] == "failed"
    assert any("basenames are ambiguous" in error for error in report["errors"])
    assert report["source_manifest"]["complete"] is False


def test_duplicate_metadata_basenames_across_tables_are_ambiguous(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    source = tmp_path / "crashes_2025.csv"
    _make_database(database)
    _write_crash_source(source)
    with closing(sqlite3.connect(database)) as connection, connection:
        _insert_file_load(connection, "parties", "crashes_2025.csv", rows_read=0, rows_loaded=0)

    report = validate_snapshot(database, (source,))

    assert report["status"] == "failed"
    assert report["source_manifest"]["duplicate_loaded_basenames"] == ["crashes_2025.csv"]
    assert report["source_manifest"]["complete"] is False


def test_null_metadata_counts_fail_without_arithmetic_errors(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    _make_database(database)
    with closing(sqlite3.connect(database)) as connection, connection:
        _insert_file_load(connection, "parties", "parties_2025.csv", rows_read=None, rows_loaded=0)

    report = validate_snapshot(database, db_only=True)

    assert report["status"] == "failed"
    assert any("nonnegative integers" in error for error in report["errors"])


def test_incomplete_manifest_is_reported_and_fails(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    source = tmp_path / "crashes_2025.csv"
    _make_database(database)
    _write_crash_source(source)
    with closing(sqlite3.connect(database)) as connection, connection:
        values = {
            "record_type": "file_load",
            "table_name": "parties",
            "source_file": "parties_2025.csv",
            "year_label": "2025",
            "rows_read": 0,
            "rows_loaded": 0,
            "rows_skipped": 0,
            "orphan_rows": None,
            "converter_version": "0.1.0",
            "loaded_at_utc": "2026-01-01 00:00:00",
        }
        connection.execute(METADATA.insert_sql(), [values[name] for name in METADATA.column_names])

    report = validate_snapshot(database, (source,))

    assert report["source_manifest"]["complete"] is False
    assert report["source_manifest"]["missing_loaded_inputs"] == ["parties_2025.csv"]
    assert report["status"] == "failed"


def test_gzip_sources_are_readable_and_hashed_as_supplied(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    source = tmp_path / "crashes_2025.csv.gz"
    _make_database(database)
    plain_source = tmp_path / "crashes_2025.csv"
    _write_crash_source(plain_source)
    source.write_bytes(gzip.compress(plain_source.read_bytes()))
    plain_source.unlink()
    source.rename(tmp_path / "crashes_2025.csv")
    renamed_source = tmp_path / "crashes_2025.csv"

    report = validate_snapshot(database, (renamed_source,))

    assert report["sources"][0]["csv_record_count"] == 1
    assert report["sources"][0]["sha256"]


def test_truncated_gzip_source_produces_failed_report(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    source = tmp_path / "crashes_2025.csv"
    _make_database(database)
    source.write_bytes(gzip.compress(b"truncated")[:12])

    report = validate_snapshot(database, (source,))

    assert report["status"] == "failed"
    assert "error" in report["sources"][0]
    assert report["sources"][0]["size_bytes"] == source.stat().st_size
    assert report["sources"][0]["sha256"]


def test_db_only_mode_is_explicit_and_does_not_reconcile_sources(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    _make_database(database)

    report = validate_snapshot(database, db_only=True)

    assert report["status"] == "passed"
    assert report["validation_mode"] == "db_only"
    assert report["source_manifest"]["complete"] is None


def test_cli_writes_json_evidence(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    output = tmp_path / "validation.json"
    _make_database(database)

    exit_code = main([str(database), "--db-only", "--output", str(output)])

    assert exit_code == 0
    assert '"validation_mode": "db_only"' in output.read_text(encoding="utf-8")


def test_cli_refuses_output_that_would_overwrite_database_or_source(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    source = tmp_path / "crashes_2025.csv"
    _make_database(database)
    _write_crash_source(source)
    database_before = database.read_bytes()
    source_before = source.read_bytes()

    try:
        main([str(database), "--source", str(source), "--output", str(database)])
    except SystemExit as error:
        assert error.code == 2
    else:
        raise AssertionError("CLI accepted database as output")
    try:
        main([str(database), "--source", str(source), "--output", str(source)])
    except SystemExit as error:
        assert error.code == 2
    else:
        raise AssertionError("CLI accepted source as output")

    assert database.read_bytes() == database_before
    assert source.read_bytes() == source_before


def test_schema_version_mismatch_fails(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    _make_database(database, schema_version=SCHEMA_VERSION - 1)

    report = validate_snapshot(database, db_only=True)

    assert report["status"] == "failed"
    assert any("schema version mismatch" in error for error in report["errors"])


def test_missing_database_is_not_created(tmp_path):
    database = tmp_path / "missing.sqlite"

    report = validate_snapshot(database, db_only=True)

    assert report["status"] == "failed"
    assert not database.exists()


def test_cli_rejects_output_alias_for_missing_database(tmp_path):
    database = tmp_path / "missing.sqlite"

    try:
        main([str(database), "--db-only", "--output", str(database)])
    except SystemExit as error:
        assert error.code == 2
    else:
        raise AssertionError("CLI accepted missing database as output")

    assert not database.exists()


def test_schema_ddl_mismatch_detects_removed_foreign_key(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    _make_database(database)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DROP TABLE crash_special_conditions")
        connection.execute(
            "CREATE TABLE crash_special_conditions ("
            "collision_id INTEGER, special_condition TEXT, "
            "PRIMARY KEY (collision_id, special_condition)) STRICT"
        )

    report = validate_snapshot(database, db_only=True)

    assert report["status"] == "failed"
    assert any("schema definition mismatch" in error for error in report["errors"])


def test_schema_check_preserves_case_inside_constraint_literals(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    with closing(sqlite3.connect(database)) as connection, connection:
        create_schema(connection)
        connection.execute("DROP TABLE metadata")
        connection.execute(METADATA.create_table_sql().replace("'file_load'", "'FILE_LOAD'"))

    report = validate_snapshot(database, db_only=True)

    assert report["status"] == "failed"
    assert "schema definition mismatch: metadata" in report["errors"]


def test_quoted_newlines_count_as_one_csv_record(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    source = tmp_path / "crashes_2025.csv"
    _make_database(database)
    headers = sorted(CRASHES_SOURCE_HEADERS)
    row = [""] * len(headers)
    row[headers.index("collision id")] = "101"
    row[headers.index("sketchdesc")] = "First line\nSecond line"
    _write_crash_source(source, rows=[row])

    report = validate_snapshot(database, (source,))

    assert report["status"] == "passed"
    assert report["sources"][0]["csv_record_count"] == 1


def test_expected_crash_parent_orphans_are_reported_not_rejected(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    _make_database(database)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("INSERT INTO parties (party_id, collision_id) VALUES (201, 999)")
        connection.execute(
            "INSERT INTO metadata VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "file_load",
                "parties",
                "parties_2025.csv",
                "2025",
                1,
                1,
                0,
                None,
                "0.1.0",
                "2026-01-01 00:00:00",
            ),
        )

    report = validate_snapshot(database, db_only=True)

    assert report["status"] == "passed"
    assert report["foreign_key_check"]["expected_crash_parent_orphans"]["count"] == 1
    assert len(report["foreign_key_check"]["expected_crash_parent_orphans"]["examples"]) == 1
    assert report["foreign_key_check"]["unexpected"]["count"] == 0


def test_unexpected_derived_parent_reference_fails(tmp_path):
    database = tmp_path / "snapshot.sqlite"
    _make_database(database)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO crash_special_conditions (collision_id, special_condition) "
            "VALUES (999, 'Fatal')"
        )

    report = validate_snapshot(database, db_only=True)

    assert report["status"] == "failed"
    assert report["foreign_key_check"]["unexpected"]["count"] == 1
