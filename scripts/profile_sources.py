#!/usr/bin/env python3
"""Profile CCRS CSV sources in a bounded prefix or an explicit full scan."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ccrs_to_sqlite import __version__
from ccrs_to_sqlite.color_map import normalize_colors
from ccrs_to_sqlite.load import (
    CRASHES_SOURCE,
    INJURED_SOURCE,
    MAX_CSV_FIELD_SIZE,
    PARTIES_SOURCE,
    SourceKind,
    year_label_from,
)
from ccrs_to_sqlite.make_map import normalize_make
from ccrs_to_sqlite.open_record import PARSE_ERROR_MODES, ParseErrorMode, open_source_file
from ccrs_to_sqlite.schema import (
    INTEGER,
    VEHICLES,
    PairedColumn,
    check_expected_headers,
    column_positions,
    convert_row,
    index_header_row,
)
from ccrs_to_sqlite.vehicles import VehicleGroupPlan, VehiclePlan, plan_vehicles, vehicle_rows

DEFAULT_RECORD_LIMIT = 1_000
# Vehicle type IDs are two-digit codes, so one type field can hold up to 100
# IDs before descriptions multiply them. 200 keeps every ID with headroom for
# description variants. Free-text fields such as city names still hit the cap.
MAX_CATEGORY_VALUES = 200
MAX_CATEGORY_TEXT_LENGTH = 120
MAX_EXAMPLES = 10
MAX_EXAMPLE_TEXT_LENGTH = 160
LEADING_ZERO = re.compile(r"[+-]?0[0-9]+\Z")
SOURCE_KINDS = (CRASHES_SOURCE, PARTIES_SOURCE, INJURED_SOURCE)
VEHICLE_NUMBER_INDEX = VEHICLES.column_names.index("vehicle_number")

CATEGORY_COLUMNS: dict[str, tuple[str, ...]] = {
    "crashes": (
        "county_code",
        "city_code",
        "city_name",
        "collision_type_code",
        "collision_type_description",
        "motor_vehicle_involved_with_code",
        "motor_vehicle_involved_with_description",
        "pedestrian_action_code",
        "pedestrian_action_description",
        "roadway_surface_code",
        "traffic_control_device_code",
        "primary_collision_factor_code",
        "hit_run",
        "weather_1",
        "weather_2",
        "lighting_code",
        "lighting_description",
        "road_condition_1",
        "road_condition_2",
        "special_condition",
    ),
    "parties": (
        "party_type",
        "is_at_fault",
        "sobriety_drug_physical_code_1",
        "sobriety_drug_physical_description_1",
        "sobriety_drug_physical_code_2",
        "sobriety_drug_physical_description_2",
        "special_information",
        "movement_preceding_collision_code",
        "movement_preceding_collision_description",
    ),
    "injured_witness_passengers": (
        "extent_of_injury_code",
        "injured_person_type",
        "is_witness_only",
        "is_passenger_only",
    ),
}

CATEGORY_PAIRS: dict[str, dict[str, tuple[str, ...]]] = {
    "crashes": {
        "county_city": ("county_code", "city_name"),
        "collision_type": ("collision_type_code", "collision_type_description"),
        "motor_vehicle_involved_with": (
            "motor_vehicle_involved_with_code",
            "motor_vehicle_involved_with_description",
        ),
        "pedestrian_action": ("pedestrian_action_code", "pedestrian_action_description"),
        "lighting": ("lighting_code", "lighting_description"),
    },
    "parties": {},
    "injured_witness_passengers": {},
}


class BoundedCategoryCounts:
    """Count common source values without retaining an unbounded vocabulary."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.overflow_record_count = 0
        self.overlong_record_count = 0
        self.overlong_examples: list[str] = []

    def add(self, values: tuple[str, ...]) -> None:
        if len(values) == 1:
            label = values[0]
        else:
            label = json.dumps(values, ensure_ascii=False, separators=(",", ":"))

        if len(label) > MAX_CATEGORY_TEXT_LENGTH:
            self.overlong_record_count += 1
            if len(self.overlong_examples) < MAX_EXAMPLES:
                self.overlong_examples.append(label[:MAX_EXAMPLE_TEXT_LENGTH])
            return

        if label in self.counts:
            self.counts[label] += 1
        elif len(self.counts) < MAX_CATEGORY_VALUES:
            self.counts[label] = 1
        else:
            self.overflow_record_count += 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "counts": self.counts,
            "overflow_record_count": self.overflow_record_count,
            "overlong_record_count": self.overlong_record_count,
            "overlong_examples": self.overlong_examples,
            "truncated": bool(self.overflow_record_count or self.overlong_record_count),
        }


def profile_sources(
    source_paths: tuple[Path, ...],
    *,
    limit: int | None,
    parse_error: ParseErrorMode = "strict",
) -> dict[str, Any]:
    """Return JSON-ready source profiles; ``limit=None`` scans to EOF."""
    sources = [_profile_source(path, limit=limit, parse_error=parse_error) for path in source_paths]
    errors = [
        f"{source['path']}: {source['scan_error']}"
        for source in sources
        if source.get("scan_error") is not None
    ]
    return {
        "generated_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "tool_version": __version__,
        "mode": "full" if limit is None else "bounded_prefix",
        "record_limit_per_file": limit,
        "parse_error": parse_error,
        "limits": {
            "category_values_per_field": MAX_CATEGORY_VALUES,
            "category_text_characters": MAX_CATEGORY_TEXT_LENGTH,
            "examples_per_diagnostic": MAX_EXAMPLES,
            "example_text_characters": MAX_EXAMPLE_TEXT_LENGTH,
        },
        "interpretation": (
            "Source profiles document observed converter and category evidence. They do not prove "
            "historical source identity, source completeness, or semantic parity. Row conversion "
            "counts do not check duplicate keys or guarantee database load success."
        ),
        "status": "failed" if errors else "completed",
        "scan_errors": errors,
        "sources": sources,
    }


def _profile_source(
    path: Path, *, limit: int | None, parse_error: ParseErrorMode
) -> dict[str, Any]:
    source: dict[str, Any] = {
        "path": str(path.resolve()),
        "basename": path.name,
        "year": year_label_from(path),
        "scan_status": "failed",
        "scan_error": None,
        "coverage": {
            "mode": "bounded_prefix" if limit is not None else "full_file",
            "record_limit": limit,
            "records_examined": 0,
            "reached_eof": False,
            "complete": False,
            "stop_reason": "not_started",
        },
        "record_counts": {},
        "header": {"valid": False, "field_count": None, "errors": []},
        "row_width_examples": [],
        "table_conversion_failure_examples": [],
        "missing_primary_key_examples": [],
        "vehicle_conversion_failure_examples": [],
        "paired_conversion_counts": {},
        "leading_zero_lexemes": {},
        "categorical_values": {},
        "stated_age_counts": None,
        "make_colour_coverage": None,
    }

    try:
        if not path.is_file():
            raise FileNotFoundError(f"source is not a file: {path}")
        stat = path.stat()
        source.update(
            {
                "size_bytes": stat.st_size,
                "modified_at_utc": datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(
                    timespec="seconds"
                ),
            }
        )
        _scan_source(path, source, limit=limit, parse_error=parse_error)
    except (OSError, EOFError, UnicodeError, csv.Error, ValueError, zlib.error) as error:
        message = str(error)
        source["scan_error"] = _bounded_text(message, MAX_EXAMPLE_TEXT_LENGTH)
        source["scan_error_truncated"] = len(message) > MAX_EXAMPLE_TEXT_LENGTH
        if not source["header"]["valid"]:
            source["header"]["errors"] = [source["scan_error"]]
        source["coverage"]["stop_reason"] = "read_or_validation_error"
        source["scan_status"] = "failed"
    return source


def _scan_source(
    path: Path,
    source: dict[str, Any],
    *,
    limit: int | None,
    parse_error: ParseErrorMode,
) -> None:
    with open_source_file(path, parse_error) as source_file, _field_size_limit():
        reader = csv.reader(source_file, strict=True)
        try:
            header = next(reader)
        except StopIteration:
            raise ValueError("source CSV is empty") from None

        header_positions = index_header_row(header, path.name)
        kind = _match_source_kind(header_positions)
        source["source_family"] = kind.name
        source["header"] = {"valid": True, "field_count": len(header), "errors": []}
        positions = column_positions(kind.table, header_positions)
        vehicle_plan = plan_vehicles(header_positions) if kind.splits_vehicles else None
        state = _new_profile_state(kind, header_positions, vehicle_plan)
        source["record_counts"] = state["record_counts"]
        source["paired_conversion_counts"] = {
            column.name: {"non_null_count": 0, "null_count": 0}
            for column in kind.table.columns
            if isinstance(column, PairedColumn)
        }

        record_number = 0
        reached_eof = False
        try:
            while limit is None or record_number < limit:
                try:
                    row = next(reader)
                except StopIteration:
                    reached_eof = True
                    break

                record_number += 1
                source["coverage"]["records_examined"] = record_number
                state["record_counts"]["records_examined"] += 1
                if len(row) != len(header):
                    state["record_counts"]["row_width_error_count"] += 1
                    if len(source["row_width_examples"]) < MAX_EXAMPLES:
                        source["row_width_examples"].append(
                            {"logical_record_number": record_number, "field_count": len(row)}
                        )
                    continue

                _collect_raw_evidence(row, state)
                try:
                    values = convert_row(kind.table, row, positions)
                except ValueError as error:
                    state["record_counts"]["table_conversion_failure_count"] += 1
                    _append_error_example(
                        source["table_conversion_failure_examples"], record_number, error
                    )
                    continue

                state["record_counts"]["table_conversion_success_count"] += 1
                for index, column in enumerate(kind.table.columns):
                    if isinstance(column, PairedColumn):
                        outcome = "null_count" if values[index] is None else "non_null_count"
                        source["paired_conversion_counts"][column.name][outcome] += 1

                primary_key = kind.table.rowid_alias
                primary_key_index = (
                    kind.table.column_names.index(primary_key) if primary_key else None
                )
                if primary_key_index is not None and values[primary_key_index] is None:
                    state["record_counts"]["missing_primary_key_count"] += 1
                    _append_error_example(
                        source["missing_primary_key_examples"],
                        record_number,
                        ValueError(f"{kind.table.name}.{primary_key} is empty"),
                    )
                    continue

                state["record_counts"]["table_conversion_and_primary_key_success_count"] += 1
                if vehicle_plan is None:
                    continue

                _collect_eligible_vehicle_evidence(row, state)
                try:
                    converted_vehicles = vehicle_rows(vehicle_plan, row)
                except ValueError as error:
                    state["record_counts"]["vehicle_conversion_failure_count"] += 1
                    _append_error_example(
                        source["vehicle_conversion_failure_examples"], record_number, error
                    )
                    continue

                state["record_counts"]["vehicle_rows_converted_count"] += len(converted_vehicles)
                for converted_vehicle in converted_vehicles:
                    vehicle_number = converted_vehicle[VEHICLE_NUMBER_INDEX]
                    state["make_colour_coverage"][f"vehicle_{vehicle_number}"][
                        "vehicle_rows_converted_count"
                    ] += 1
        finally:
            _finalize_profile_state(source, state)

        source["coverage"].update(
            {
                "reached_eof": reached_eof,
                "complete": reached_eof,
                "stop_reason": "end_of_file" if reached_eof else "record_limit",
            }
        )
        source["scan_status"] = "complete" if reached_eof else "sampled"


def _match_source_kind(header_positions: dict[str, int]) -> SourceKind:
    matches: list[SourceKind] = []
    errors: list[str] = []
    for kind in SOURCE_KINDS:
        try:
            check_expected_headers(header_positions, kind.expected_headers, kind.name)
        except ValueError as error:
            errors.append(f"{kind.name}: {_bounded_text(str(error), 240)}")
        else:
            matches.append(kind)

    if len(matches) == 1:
        return matches[0]

    reason = "header does not match exactly one supported CCRS source family"
    if errors:
        reason += "; " + " | ".join(errors)
    raise ValueError(reason)


def _new_profile_state(
    kind: SourceKind,
    header_positions: dict[str, int],
    vehicle_plan: VehiclePlan | None,
) -> dict[str, Any]:
    leading_zero_columns = {
        column.name: {"count": 0, "examples": []}
        for column in kind.table.columns
        if column.sql_type == INTEGER and column.normalized_source_headers
    }
    categorical_values: dict[str, BoundedCategoryCounts] = {}
    for column_name in CATEGORY_COLUMNS[kind.table.name]:
        categorical_values[column_name] = BoundedCategoryCounts()
    for pair_name in CATEGORY_PAIRS[kind.table.name]:
        categorical_values[pair_name] = BoundedCategoryCounts()
    if vehicle_plan is not None:
        for group in vehicle_plan.groups:
            categorical_values[f"vehicle_{group.vehicle_number}_type"] = BoundedCategoryCounts()
            for column_name in group.positions:
                column = VEHICLES.column(column_name)
                if column.sql_type == INTEGER:
                    leading_zero_columns[f"vehicle_{group.vehicle_number}.{column_name}"] = {
                        "count": 0,
                        "examples": [],
                    }

    return {
        "kind": kind,
        "header_positions": header_positions,
        "vehicle_plan": vehicle_plan,
        "record_counts": {
            "records_examined": 0,
            "row_width_error_count": 0,
            "table_conversion_success_count": 0,
            "table_conversion_failure_count": 0,
            "missing_primary_key_count": 0,
            "table_conversion_and_primary_key_success_count": 0,
            "vehicle_conversion_failure_count": 0,
            "vehicle_rows_converted_count": 0,
        },
        "leading_zero_lexemes": leading_zero_columns,
        "categorical_values": categorical_values,
        "stated_age_counts": {"zero_count": 0, "blank_count": 0},
        "make_colour_coverage": _new_make_colour_coverage() if vehicle_plan else None,
    }


def _new_make_colour_coverage() -> dict[str, dict[str, Any]]:
    return {
        f"vehicle_{vehicle_number}": {
            "populated_raw_group_count": 0,
            "eligible_raw_group_count": 0,
            "vehicle_rows_converted_count": 0,
            "make": {
                "raw_blank_count": 0,
                "raw_nonempty_count": 0,
                "mapped_count": 0,
                "unmapped_nonempty_count": 0,
            },
            "colour": {
                "raw_blank_count": 0,
                "raw_nonempty_count": 0,
                "any_normalized_output_count": 0,
                "no_normalized_output_nonempty_count": 0,
                "second_tone_output_count": 0,
            },
        }
        for vehicle_number in (1, 2)
    }


def _collect_raw_evidence(row: list[str], state: dict[str, Any]) -> None:
    kind: SourceKind = state["kind"]
    header_positions: dict[str, int] = state["header_positions"]

    for column_name in CATEGORY_COLUMNS[kind.table.name]:
        column = kind.table.column(column_name)
        headers = column.normalized_source_headers
        state["categorical_values"][column_name].add(
            tuple(row[header_positions[h]] for h in headers)
        )

    for pair_name, raw_headers in CATEGORY_PAIRS[kind.table.name].items():
        headers = tuple(
            header
            for column_name in raw_headers
            for header in kind.table.column(column_name).normalized_source_headers
        )
        state["categorical_values"][pair_name].add(tuple(row[header_positions[h]] for h in headers))

    for column in kind.table.columns:
        if column.sql_type != INTEGER or not column.normalized_source_headers:
            continue
        for header in column.normalized_source_headers:
            lexeme = row[header_positions[header]].strip()
            if LEADING_ZERO.fullmatch(lexeme):
                stat = state["leading_zero_lexemes"][column.name]
                stat["count"] += 1
                if len(stat["examples"]) < MAX_EXAMPLES:
                    stat["examples"].append(_bounded_text(lexeme, MAX_EXAMPLE_TEXT_LENGTH))

    if kind.table.name in ("parties", "injured_witness_passengers"):
        age_header = kind.table.column("stated_age").normalized_source_headers[0]
        age = row[header_positions[age_header]].strip()
        if age == "0":
            state["stated_age_counts"]["zero_count"] += 1
        elif not age:
            state["stated_age_counts"]["blank_count"] += 1

    vehicle_plan: VehiclePlan | None = state["vehicle_plan"]
    if vehicle_plan is None:
        return

    for group in _populated_groups(vehicle_plan, row):
        state["make_colour_coverage"][f"vehicle_{group.vehicle_number}"][
            "populated_raw_group_count"
        ] += 1
        type_pair = (
            row[group.positions["type_id"]],
            row[group.positions["type_description"]],
        )
        state["categorical_values"][f"vehicle_{group.vehicle_number}_type"].add(type_pair)
        for column_name, position in group.positions.items():
            column = VEHICLES.column(column_name)
            if column.sql_type != INTEGER:
                continue
            lexeme = row[position].strip()
            if LEADING_ZERO.fullmatch(lexeme):
                stat = state["leading_zero_lexemes"][
                    f"vehicle_{group.vehicle_number}.{column_name}"
                ]
                stat["count"] += 1
                if len(stat["examples"]) < MAX_EXAMPLES:
                    stat["examples"].append(_bounded_text(lexeme, MAX_EXAMPLE_TEXT_LENGTH))


def _populated_groups(vehicle_plan: VehiclePlan, row: list[str]) -> tuple[VehicleGroupPlan, ...]:
    return tuple(
        group
        for group in vehicle_plan.groups
        if any(row[position].strip() for position in group.positions.values())
    )


def _collect_eligible_vehicle_evidence(row: list[str], state: dict[str, Any]) -> None:
    """Count make and colour coverage for populated groups on rows the loader keeps.

    Called only after the row converts and has a primary key, matching the
    rows whose vehicle groups the loader passes to the make and colour maps.
    """
    vehicle_plan: VehiclePlan = state["vehicle_plan"]
    for group in _populated_groups(vehicle_plan, row):
        coverage = state["make_colour_coverage"][f"vehicle_{group.vehicle_number}"]
        coverage["eligible_raw_group_count"] += 1
        make_raw = row[group.positions["make_raw"]]
        _update_map_coverage(coverage["make"], make_raw, normalize_make(make_raw) is not None)
        color_raw = row[group.positions["color_raw"]]
        first_color, second_color = normalize_colors(color_raw)
        _update_color_coverage(coverage["colour"], color_raw, first_color, second_color)


def _update_map_coverage(stats: dict[str, int], raw_value: str, is_mapped: bool) -> None:
    if raw_value.strip():
        stats["raw_nonempty_count"] += 1
        if is_mapped:
            stats["mapped_count"] += 1
        else:
            stats["unmapped_nonempty_count"] += 1
    else:
        stats["raw_blank_count"] += 1


def _update_color_coverage(
    stats: dict[str, int],
    raw_value: str,
    first_color: str | None,
    second_color: str | None,
) -> None:
    if not raw_value.strip():
        stats["raw_blank_count"] += 1
        return

    stats["raw_nonempty_count"] += 1
    if first_color is None and second_color is None:
        stats["no_normalized_output_nonempty_count"] += 1
    else:
        stats["any_normalized_output_count"] += 1
    if second_color is not None:
        stats["second_tone_output_count"] += 1


def _finalize_profile_state(source: dict[str, Any], state: dict[str, Any]) -> None:
    source["record_counts"] = state["record_counts"]
    source["leading_zero_lexemes"] = state["leading_zero_lexemes"]
    source["categorical_values"] = {
        name: counts.as_dict() for name, counts in state["categorical_values"].items()
    }
    source["stated_age_counts"] = state["stated_age_counts"]
    source["make_colour_coverage"] = state["make_colour_coverage"]


def _append_error_example(
    examples: list[dict[str, Any]], record_number: int, error: Exception
) -> None:
    if len(examples) >= MAX_EXAMPLES:
        return
    message = str(error)
    examples.append(
        {
            "logical_record_number": record_number,
            "message_excerpt": _bounded_text(message, MAX_EXAMPLE_TEXT_LENGTH),
            "message_truncated": len(message) > MAX_EXAMPLE_TEXT_LENGTH,
        }
    )


def _bounded_text(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit]


@contextmanager
def _field_size_limit() -> Iterator[None]:
    previous = csv.field_size_limit()
    csv.field_size_limit(MAX_CSV_FIELD_SIZE)
    try:
        yield
    finally:
        csv.field_size_limit(previous)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Profile CCRS CSV or gzip files without converting or changing them."
    )
    parser.add_argument(
        "--source",
        action="append",
        type=Path,
        dest="source_paths",
        required=True,
        help="one CCRS crash, party, or injured/witness/passenger source file; repeatable",
    )
    parser.add_argument("--output", type=Path, required=True, help="new JSON report path")
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help=f"maximum logical CSV records per file (default: {DEFAULT_RECORD_LIMIT})",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="scan every logical record in each source file",
    )
    parser.add_argument(
        "--parse-error",
        choices=PARSE_ERROR_MODES,
        default="strict",
        help="undecodable byte handling, as in the converter (default: strict)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    arguments = parser.parse_args(argv)
    if arguments.full and arguments.limit is not None:
        parser.error("--full and --limit cannot be used together")
    if arguments.limit is not None and arguments.limit < 1:
        parser.error("--limit must be a positive integer")

    limit = None if arguments.full else (arguments.limit or DEFAULT_RECORD_LIMIT)
    _check_output_path(parser, arguments.output, arguments.source_paths)
    report = profile_sources(
        tuple(arguments.source_paths), limit=limit, parse_error=arguments.parse_error
    )
    try:
        with arguments.output.open("x", encoding="utf-8") as report_file:
            report_file.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    except OSError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0 if report["status"] == "completed" else 1


def _check_output_path(
    parser: argparse.ArgumentParser, output_path: Path, source_paths: list[Path]
) -> None:
    output_absolute = output_path.resolve()
    if any(output_absolute == source.resolve() for source in source_paths):
        parser.error("--output must not name a source file")
    if output_path.exists() or output_path.is_symlink():
        parser.error(f"--output already exists: {output_path}")


if __name__ == "__main__":
    sys.exit(main())
