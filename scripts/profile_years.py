#!/usr/bin/env python3
"""Profile every numerically-typed column across a directory of source files.

The schema was typed from the 2025 file alone. `city_code` is what that cost:
it parsed cleanly as INTEGER and silently dropped its zero padding, so the
skip count never saw it. This finds that class of mistake -- a leading zero in
a column typed INTEGER -- plus any value that would now be skipped outright.

Run it against a fresh download before trusting the schema on a year it has
not seen:

    python scripts/profile_years.py /path/to/ccrs-data

It reads the CSVs directly and builds no database, so it costs one pass over
the files rather than a full conversion.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

from ccrs_to_sqlite.schema import (
    CRASHES,
    INJURED_WITNESS_PASSENGERS,
    INTEGER,
    PARTIES,
    REAL,
    VEHICLE_GROUP_HEADERS,
    VEHICLES,
    Column,
    index_header_row,
    normalize_header,
)

# Free-text fields in the sources run long enough to trip the csv module's
# default field cap.
FIELD_SIZE_LIMIT = 16 * 1024 * 1024

EXAMPLES_KEPT = 5


def numeric_targets(table, extra=()):
    """(normalized header, qualified name, sql_type, converter) for numeric columns."""
    targets = []
    for column in table.columns:
        if not isinstance(column, Column) or column.source_header is None:
            continue
        if column.sql_type in (INTEGER, REAL):
            targets.append(
                (
                    normalize_header(column.source_header),
                    f"{table.name}.{column.name}",
                    column.sql_type,
                    column.convert,
                )
            )
    return targets + list(extra)


def vehicle_targets():
    """The inline vehicle columns, which live on the parties row but type into vehicles."""
    targets = []
    by_name = {c.name: c for c in VEHICLES.columns if isinstance(c, Column)}
    for number, group in enumerate(VEHICLE_GROUP_HEADERS, start=1):
        for column_name, header in group.items():
            column = by_name[column_name]
            if column.sql_type in (INTEGER, REAL):
                targets.append(
                    (
                        normalize_header(header),
                        f"vehicles.{column_name} (group {number})",
                        column.sql_type,
                        column.convert,
                    )
                )
    return targets


def kinds():
    return {
        "crashes": numeric_targets(CRASHES),
        "parties": numeric_targets(PARTIES, vehicle_targets()),
        "injuredwitnesspassengers": numeric_targets(INJURED_WITNESS_PASSENGERS),
    }


def blank():
    return {
        "non_empty": 0,
        "leading_zero": 0,
        "leading_zero_examples": [],
        "failures": 0,
        "failure_examples": [],
        "sql_type": "",
    }


def profile_file(path, targets, stats):
    rows = 0
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        positions = index_header_row(next(reader), path.name)
        plan = [
            (positions[header], name, sql_type, convert)
            for header, name, sql_type, convert in targets
        ]
        for row in reader:
            rows += 1
            if len(row) != len(positions):
                continue
            for index, name, sql_type, convert in plan:
                cell = row[index].strip()
                if not cell:
                    continue

                entry = stats[name]
                entry["sql_type"] = sql_type
                entry["non_empty"] += 1

                # The city_code signature: parses as a number, but the padding
                # is data. INTEGER would drop it and nothing would complain.
                if sql_type == INTEGER and len(cell) > 1 and cell[0] == "0" and cell.isdigit():
                    entry["leading_zero"] += 1
                    if len(entry["leading_zero_examples"]) < EXAMPLES_KEPT:
                        entry["leading_zero_examples"].append(f"{path.name}: {cell}")

                try:
                    convert(cell)
                except ValueError as error:
                    entry["failures"] += 1
                    if len(entry["failure_examples"]) < EXAMPLES_KEPT:
                        entry["failure_examples"].append(f"{path.name}: {error}")
    return rows


def report(stats, heading, key, detail):
    print(f"\n=== {heading} ===")
    found = False
    for columns in stats.values():
        for name, entry in sorted(columns.items()):
            if entry[key]:
                found = True
                print(f"{name}: {entry[key]:,} of {entry['non_empty']:,}")
                for example in entry[detail][:3]:
                    print(f"    {example}")
    if not found:
        print("none")


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("data_dir", type=Path, help="directory holding the source CSVs")
    parser.add_argument(
        "--out",
        type=Path,
        help="write the full per-column tally here as JSON (default: no JSON output)",
    )
    return parser


def main(argv=None):
    arguments = build_parser().parse_args(argv)
    csv.field_size_limit(FIELD_SIZE_LIMIT)

    targets_by_kind = kinds()
    stats = {kind: defaultdict(blank) for kind in targets_by_kind}
    counts = {}
    for kind, targets in targets_by_kind.items():
        for path in sorted(arguments.data_dir.glob(f"{kind}_*.csv")):
            counts[path.name] = profile_file(path, targets, stats[kind])
            print(f"{path.name}: {counts[path.name]:,} rows", flush=True)

    if not counts:
        print(f"no source CSVs found in {arguments.data_dir}", file=sys.stderr)
        return 1

    if arguments.out is not None:
        arguments.out.write_text(
            json.dumps({"row_counts": counts, "columns": stats}, indent=2), encoding="utf-8"
        )
        print(f"\nwrote {arguments.out}")

    report(
        stats,
        "columns with leading zeros (INTEGER typing would lose data)",
        "leading_zero",
        "leading_zero_examples",
    )
    report(stats, "columns with values that would be skipped", "failures", "failure_examples")
    return 0


if __name__ == "__main__":
    sys.exit(main())
