"""Check source profiling bounds and converter evidence on small CSV fixtures."""

import csv
import gzip
import json
from collections.abc import Iterable
from pathlib import Path

import pytest

from ccrs_to_sqlite.load import CRASHES_SOURCE, INJURED_SOURCE, PARTIES_SOURCE, SourceKind
from scripts.profile_sources import (
    MAX_CATEGORY_TEXT_LENGTH,
    MAX_CATEGORY_VALUES,
    MAX_EXAMPLE_TEXT_LENGTH,
    BoundedCategoryCounts,
    main,
    profile_sources,
)


def write_source(
    path: Path,
    kind: SourceKind,
    rows: Iterable[dict[str, str]],
    *,
    headers: list[str] | None = None,
) -> Path:
    header_cells = sorted(kind.expected_headers) if headers is None else headers
    positions = {header: index for index, header in enumerate(header_cells)}
    with path.open("w", encoding="utf-8", newline="") as source_file:
        writer = csv.writer(source_file)
        writer.writerow(header_cells)
        for cells in rows:
            row = [""] * len(header_cells)
            for header, value in cells.items():
                row[positions[header]] = value
            writer.writerow(row)
    return path


def source_report(source_path, *, limit=None):
    return profile_sources((source_path,), limit=limit)["sources"][0]


def test_crash_profile_reuses_paired_converters_and_integer_source_types(tmp_path):
    source = write_source(
        tmp_path / "crashes_2025.csv",
        CRASHES_SOURCE,
        [
            {
                "collision id": "000123",
                "crash date time": "1/14/2025 12:00:00 AM",
                "crash time description": "0750",
                "notificationdate": "1/14/2025 12:00:00 AM",
                "notificationtimedescription": "0815",
                "county code": "007",
                "city code": "0109",
                "city name": "Oakland",
                "numberinjured": "02",
                "primary collision factor code": "-",
                "hitrun": "",
            }
        ],
    )

    report = source_report(source)

    assert report["scan_status"] == "complete"
    assert report["source_family"] == "crashes"
    assert report["year"] == "2025"
    assert report["record_counts"]["records_examined"] == 1
    assert report["paired_conversion_counts"] == {
        "crash_time": {"non_null_count": 1, "null_count": 0},
        "notification_time": {"non_null_count": 1, "null_count": 0},
    }
    assert report["leading_zero_lexemes"]["collision_id"]["count"] == 1
    assert report["leading_zero_lexemes"]["county_code"]["examples"] == ["007"]
    assert report["leading_zero_lexemes"]["number_injured"]["count"] == 1
    assert "city_code" not in report["leading_zero_lexemes"]
    assert report["categorical_values"]["county_city"]["counts"] == {'["007","Oakland"]': 1}


def test_paired_time_counts_separate_resolved_values_from_nulls(tmp_path):
    source = write_source(
        tmp_path / "crashes_2025.csv",
        CRASHES_SOURCE,
        [
            {
                "collision id": "1",
                "crash date time": "1/14/2025 12:00:00 AM",
                "crash time description": "",
                "notificationdate": "",
                "notificationtimedescription": "",
            }
        ],
    )

    report = source_report(source)

    assert report["record_counts"]["table_conversion_success_count"] == 1
    assert report["paired_conversion_counts"] == {
        "crash_time": {"non_null_count": 0, "null_count": 1},
        "notification_time": {"non_null_count": 0, "null_count": 1},
    }


def test_party_profile_separates_raw_groups_from_vehicle_conversion_output(tmp_path):
    source = write_source(
        tmp_path / "parties_2025.csv",
        PARTIES_SOURCE,
        [
            {
                "partyid": "1",
                "collisionid": "10",
                "partytype": "Driver",
                "isatfault": "True",
                "statedage": "0",
                "vehicle1typeid": "022",
                "vehicle1typedesc": "PickupsAndPanels",
                "vehicle1year": "02020",
                "vehicle1make": "TOYT",
                "vehicle1color": "WHI",
            },
            {
                "partyid": "2",
                "collisionid": "11",
                "partytype": "Pedestrian",
                "isatfault": "",
                "statedage": "",
                "vehicle1typeid": "22",
                "vehicle1typedesc": "PickupsAndPanels",
                "vehicle1year": "not-a-year",
                "vehicle1make": "MYSTERY",
                "vehicle1color": "CHARTREUSE",
            },
            {
                "partyid": "3",
                "collisionid": "12",
                "partytype": "Other",
                "vehicle2typeid": "22",
                "vehicle2typedesc": "PickupsAndPanels",
                "vehicle2year": "2021",
                "vehicle2make": "FORD",
                "vehicle2color": "BLK/WHI",
            },
            {
                "partyid": "",
                "collisionid": "13",
                "partytype": "Driver",
                "vehicle1typeid": "22",
                "vehicle1typedesc": "PickupsAndPanels",
                "vehicle1make": "FORD",
                "vehicle1color": "GRY",
            },
        ],
    )

    report = source_report(source)

    counts = report["record_counts"]
    assert counts["table_conversion_success_count"] == 4
    assert counts["table_conversion_failure_count"] == 0
    assert counts["table_conversion_and_primary_key_success_count"] == 3
    assert counts["missing_primary_key_count"] == 1
    assert counts["vehicle_conversion_failure_count"] == 1
    assert counts["vehicle_rows_converted_count"] == 2
    assert report["stated_age_counts"] == {"zero_count": 1, "blank_count": 3}

    # Row 4 has a populated group but no primary key, so the loader never maps it.
    first = report["make_colour_coverage"]["vehicle_1"]
    assert first["populated_raw_group_count"] == 3
    assert first["eligible_raw_group_count"] == 2
    assert first["vehicle_rows_converted_count"] == 1
    assert first["make"] == {
        "raw_blank_count": 0,
        "raw_nonempty_count": 2,
        "mapped_count": 1,
        "unmapped_nonempty_count": 1,
    }
    assert (
        first["make"]["raw_blank_count"] + first["make"]["raw_nonempty_count"]
        == (first["eligible_raw_group_count"])
    )
    assert first["colour"]["raw_nonempty_count"] == 2
    assert first["colour"]["any_normalized_output_count"] == 1
    assert first["colour"]["no_normalized_output_nonempty_count"] == 1
    assert report["leading_zero_lexemes"]["vehicle_1.type_id"]["examples"] == ["022"]
    assert report["leading_zero_lexemes"]["vehicle_1.year"]["examples"] == ["02020"]
    assert (
        report["categorical_values"]["vehicle_1_type"]["counts"]['["022","PickupsAndPanels"]'] == 1
    )

    second = report["make_colour_coverage"]["vehicle_2"]
    assert second["populated_raw_group_count"] == 1
    assert second["eligible_raw_group_count"] == 1
    assert second["vehicle_rows_converted_count"] == 1
    assert second["colour"]["second_tone_output_count"] == 1
    assert report["vehicle_conversion_failure_examples"][0]["logical_record_number"] == 2


def test_injured_source_profiles_role_injury_and_unknown_age_zero(tmp_path):
    source = write_source(
        tmp_path / "injuredwitnesspassengers_2025.csv",
        INJURED_SOURCE,
        [
            {
                "collisionid": "1",
                "injuredwitpassid": "2",
                "statedage": "0",
                "extentofinjurycode": "Fatal",
                "injuredpersontype": "Pedestrian",
                "iswitnessonly": "False",
            }
        ],
    )

    report = source_report(source)

    assert report["source_family"] == "injuredwitnesspassengers"
    assert report["stated_age_counts"] == {"zero_count": 1, "blank_count": 0}
    assert report["categorical_values"]["injured_person_type"]["counts"] == {"Pedestrian": 1}
    assert report["categorical_values"]["extent_of_injury_code"]["counts"] == {"Fatal": 1}


def test_width_errors_are_anomalies_but_do_not_make_a_complete_scan_incomplete(tmp_path):
    source = tmp_path / "crashes_2025.csv"
    header = sorted(CRASHES_SOURCE.expected_headers)
    valid = [""] * len(header)
    valid[header.index("collision id")] = "1"
    long_row = [""] * (len(header) + 1)
    long_row[header.index("collision id")] = "2"
    bad_value = [""] * len(header)
    bad_value[header.index("collision id")] = "3"
    bad_value[header.index("numberinjured")] = "not-an-integer"
    with source.open("w", encoding="utf-8", newline="") as source_file:
        writer = csv.writer(source_file)
        writer.writerow(header)
        writer.writerows([valid, long_row, bad_value])

    report = source_report(source)

    assert report["scan_status"] == "complete"
    assert report["coverage"]["complete"] is True
    assert report["coverage"]["records_examined"] == 3
    assert report["record_counts"]["row_width_error_count"] == 1
    assert report["record_counts"]["table_conversion_failure_count"] == 1
    assert report["record_counts"]["table_conversion_success_count"] == 1
    assert report["table_conversion_failure_examples"][0]["logical_record_number"] == 3


def test_bounded_limit_counts_logical_rows_including_ragged_rows(tmp_path):
    source = tmp_path / "crashes_2025.csv"
    header = sorted(CRASHES_SOURCE.expected_headers)
    valid = [""] * len(header)
    valid[header.index("collision id")] = "1"
    ragged = [""] * (len(header) - 1)
    with source.open("w", encoding="utf-8", newline="") as source_file:
        writer = csv.writer(source_file)
        writer.writerow(header)
        writer.writerows([valid, ragged, valid])

    report = source_report(source, limit=2)

    assert report["scan_status"] == "sampled"
    assert report["coverage"] == {
        "mode": "bounded_prefix",
        "record_limit": 2,
        "records_examined": 2,
        "reached_eof": False,
        "complete": False,
        "stop_reason": "record_limit",
    }
    assert report["record_counts"]["row_width_error_count"] == 1


def test_category_counters_cap_cardinality_and_long_values(tmp_path):
    source = write_source(
        tmp_path / "crashes_2025.csv",
        CRASHES_SOURCE,
        [
            {"collision id": str(index), "city name": f"City {index}"}
            for index in range(MAX_CATEGORY_VALUES + 5)
        ]
        + [{"collision id": "46", "city name": "X" * (MAX_CATEGORY_TEXT_LENGTH + 20)}],
    )

    report = source_report(source)
    city_counts = report["categorical_values"]["city_name"]

    assert len(city_counts["counts"]) <= MAX_CATEGORY_VALUES
    assert city_counts["truncated"] is True
    assert city_counts["overflow_record_count"] > 0
    assert city_counts["overlong_record_count"] == 1
    assert len(city_counts["overlong_examples"][0]) <= MAX_EXAMPLE_TEXT_LENGTH


def test_category_counts_preserve_blank_and_literal_marker_values():
    counts = BoundedCategoryCounts()

    counts.add(("",))
    counts.add((" ",))
    counts.add(("<blank>",))
    counts.add(("",))

    # Values stay as source cells: empty, whitespace-only and literal text are distinct keys.
    assert counts.as_dict()["counts"] == {"": 2, " ": 1, "<blank>": 1}


def test_field_size_limit_is_restored_after_profile(tmp_path):
    source = write_source(
        tmp_path / "crashes_2025.csv",
        CRASHES_SOURCE,
        [{"collision id": "1", "sketchdesc": "x" * 200_000}],
    )
    original_limit = csv.field_size_limit()

    report = source_report(source)

    assert report["record_counts"]["table_conversion_success_count"] == 1
    assert csv.field_size_limit() == original_limit


def test_malformed_csv_stops_scan_and_reports_incomplete_coverage(tmp_path):
    source = write_source(tmp_path / "crashes_2025.csv", CRASHES_SOURCE, [{"collision id": "1"}])
    with source.open("a", encoding="utf-8", newline="") as source_file:
        source_file.write('"unterminated\n')

    report = source_report(source)

    assert report["scan_status"] == "failed"
    assert report["coverage"]["complete"] is False
    assert report["coverage"]["stop_reason"] == "read_or_validation_error"
    assert "unexpected end of data" in report["scan_error"]
    assert report["coverage"]["records_examined"] == 1
    assert report["record_counts"]["table_conversion_success_count"] == 1


def test_truncated_gzip_keeps_the_prefix_counted_before_the_error(tmp_path):
    plain = write_source(
        tmp_path / "crashes_2025.csv",
        CRASHES_SOURCE,
        [{"collision id": str(index), "city name": f"City {index}"} for index in range(2_000)],
    )
    compressed = gzip.compress(plain.read_bytes())
    truncated = tmp_path / "crashes_2025.csv.gz"
    truncated.write_bytes(compressed[: len(compressed) * 9 // 10])

    report = source_report(truncated)

    assert report["scan_status"] == "failed"
    assert report["coverage"]["complete"] is False
    assert report["coverage"]["stop_reason"] == "read_or_validation_error"
    examined = report["coverage"]["records_examined"]
    assert 0 < examined < 2_000
    assert report["record_counts"]["records_examined"] == examined
    assert report["record_counts"]["table_conversion_success_count"] == examined
    assert report["categorical_values"]["city_name"]["counts"]


def test_parse_error_mode_matches_the_converter_option(tmp_path):
    source = write_source(
        tmp_path / "crashes_2025.csv",
        CRASHES_SOURCE,
        [{"collision id": "1", "city name": "Oakland"}],
    )
    source.write_bytes(source.read_bytes().replace(b"Oakland", b"Oak\xffland"))

    strict = source_report(source)

    assert strict["scan_status"] == "failed"
    assert "utf-8" in strict["scan_error"]

    output = tmp_path / "profile.json"
    assert (
        main(
            [
                "--source",
                str(source),
                "--output",
                str(output),
                "--full",
                "--parse-error",
                "replace",
            ]
        )
        == 0
    )
    replaced = json.loads(output.read_text(encoding="utf-8"))
    assert replaced["parse_error"] == "replace"
    assert replaced["sources"][0]["scan_status"] == "complete"
    assert replaced["sources"][0]["categorical_values"]["city_name"]["counts"] == {"Oak�land": 1}


@pytest.mark.parametrize("header_problem", ["unknown", "duplicate"])
def test_unknown_and_duplicate_headers_report_failure_clearly(tmp_path, header_problem):
    headers = sorted(CRASHES_SOURCE.expected_headers)
    if header_problem == "unknown":
        headers.append("unknown column")
    else:
        headers[-1] = headers[0]
    source = write_source(tmp_path / "bad.csv", CRASHES_SOURCE, [], headers=headers)

    report = source_report(source)

    assert report["scan_status"] == "failed"
    assert report["header"]["valid"] is False
    assert report["header"]["errors"]
    assert "header" in report["scan_error"]


def test_gzip_source_uses_the_loader_opener(tmp_path):
    plain = write_source(tmp_path / "crashes_2025.csv", CRASHES_SOURCE, [{"collision id": "1"}])
    compressed = tmp_path / "crashes_2025.csv.gz"
    compressed.write_bytes(gzip.compress(plain.read_bytes()))

    report = source_report(compressed, limit=1)

    assert report["source_family"] == "crashes"
    assert report["scan_status"] == "sampled"
    assert report["coverage"]["records_examined"] == 1


def test_profile_cli_writes_json_and_refuses_source_aliases(tmp_path):
    source = write_source(tmp_path / "crashes_2025.csv", CRASHES_SOURCE, [{"collision id": "1"}])
    output = tmp_path / "profile.json"

    assert main(["--source", str(source), "--output", str(output), "--limit", "1"]) == 0
    assert json.loads(output.read_text(encoding="utf-8"))["mode"] == "bounded_prefix"
    with pytest.raises(SystemExit) as failure:
        main(["--source", str(source), "--output", str(source)])
    assert failure.value.code == 2
    assert source.is_file()


def test_profile_cli_protects_missing_source_path_aliases(tmp_path):
    missing_source = tmp_path / "not-created.csv"

    with pytest.raises(SystemExit) as failure:
        main(["--source", str(missing_source), "--output", str(missing_source)])

    assert failure.value.code == 2
    assert not missing_source.exists()


def test_full_and_limit_flags_are_mutually_exclusive(tmp_path):
    source = tmp_path / "unused.csv"

    with pytest.raises(SystemExit) as failure:
        main(
            [
                "--source",
                str(source),
                "--output",
                str(tmp_path / "out.json"),
                "--full",
                "--limit",
                "1",
            ]
        )

    assert failure.value.code == 2
