import gzip
import io
import os
import sqlite3
from contextlib import closing

import pytest

from ccrs_to_sqlite import __version__
from ccrs_to_sqlite.main import DEFAULT_OUTPUT_FILE, SourceFiles, build_parser, convert, main
from ccrs_to_sqlite.schema import FILE_LOAD_RECORD, ORPHAN_COUNT_RECORD
from tests.test_load import a_crash, a_party, a_person, write_source_file


@pytest.fixture
def progress():
    return io.StringIO()


@pytest.fixture
def sources(tmp_path):
    """One complete year: two crashes, three parties with vehicles, two people."""
    return SourceFiles(
        crashes=(write_source_file(tmp_path, "crashes", [a_crash(100), a_crash(200)]),),
        parties=(
            write_source_file(
                tmp_path,
                "parties",
                [
                    a_party(1, 100, vehicle1make="TOYT", vehicle2make="GDAN"),
                    a_party(2, 100, vehicle1make="FORD"),
                    a_party(3, 999),
                ],
            ),
        ),
        injured=(
            write_source_file(
                tmp_path,
                "injuredwitnesspassengers",
                [a_person(10, 200), a_person(11, 200, iswitnessonly="True")],
            ),
        ),
    )


def rows(database, statement):
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute(statement).fetchall()


def test_version_flag_prints_the_package_version(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])

    assert exit_info.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_no_input_arguments_is_a_usage_error():
    with pytest.raises(SystemExit) as exit_info:
        main([])

    assert exit_info.value.code == 2


def test_directory_mode_and_file_flags_are_mutually_exclusive():
    with pytest.raises(SystemExit) as exit_info:
        main(["some_dir", "--crashes", "a.csv"])

    assert exit_info.value.code == 2


def test_output_file_defaults_when_not_given():
    arguments = build_parser().parse_args(["--crashes", "crashes_2025.csv"])

    assert arguments.output_file == DEFAULT_OUTPUT_FILE


def test_file_flags_accumulate():
    arguments = build_parser().parse_args(
        ["--crashes", "a.csv", "--crashes", "b.csv", "--parties", "p.csv"]
    )

    assert [path.name for path in arguments.crashes] == ["a.csv", "b.csv"]
    assert [path.name for path in arguments.parties] == ["p.csv"]
    assert arguments.injured == []


def test_convert_writes_every_table(tmp_path, sources, progress):
    database = tmp_path / "ccrs.sqlite3"

    convert(sources, database, progress=progress)

    assert rows(database, "SELECT COUNT(*) FROM crashes") == [(2,)]
    assert rows(database, "SELECT COUNT(*) FROM parties") == [(3,)]
    assert rows(database, "SELECT COUNT(*) FROM vehicles") == [(3,)]
    assert rows(database, "SELECT COUNT(*) FROM injured_witness_passengers") == [(2,)]


def test_convert_indexes_the_finished_database(tmp_path, sources, progress):
    database = tmp_path / "ccrs.sqlite3"

    convert(sources, database, progress=progress)

    indexes = rows(
        database, "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'index_%'"
    )
    assert len(indexes) == 9


def test_convert_logs_provenance_for_every_table_not_every_file(tmp_path, sources, progress):
    """The parties file fills two tables, so it logs two rows. Otherwise nothing names vehicles."""
    database = tmp_path / "ccrs.sqlite3"

    convert(sources, database, progress=progress)

    logged = rows(
        database,
        "SELECT source_file, table_name, year_label, rows_loaded FROM metadata"
        f" WHERE record_type = '{FILE_LOAD_RECORD}' ORDER BY source_file, table_name",
    )
    assert logged == [
        ("crashes_2025.csv", "crash_special_conditions", "2025", 0),
        ("crashes_2025.csv", "crashes", "2025", 2),
        ("injuredwitnesspassengers_2025.csv", "injured_witness_passengers", "2025", 2),
        ("parties_2025.csv", "parties", "2025", 3),
        ("parties_2025.csv", "party_other_associate_factors", "2025", 0),
        ("parties_2025.csv", "party_special_information", "2025", 0),
        ("parties_2025.csv", "vehicles", "2025", 3),
    ]

    every_table = rows(
        database,
        f"SELECT DISTINCT table_name FROM metadata WHERE record_type = '{FILE_LOAD_RECORD}'",
    )
    assert {table_name for (table_name,) in every_table} == {
        "crashes",
        "parties",
        "vehicles",
        "injured_witness_passengers",
        "crash_special_conditions",
        "party_special_information",
        "party_other_associate_factors",
    }


def test_convert_counts_and_reports_orphans(tmp_path, sources, progress):
    """Party 3 points at collision 999, which no crashes file supplied."""
    database = tmp_path / "ccrs.sqlite3"

    convert(sources, database, progress=progress)

    logged = rows(
        database,
        "SELECT table_name, orphan_rows FROM metadata"
        f" WHERE record_type = '{ORPHAN_COUNT_RECORD}' ORDER BY table_name",
    )
    assert logged == [
        ("injured_witness_passengers", 0),
        ("parties", 1),
        ("vehicles", 0),
    ]
    assert "1 parties rows reference a crash that is not in this database" in progress.getvalue()


def gzipped(path):
    """Replace a source file with its gzipped twin, keeping the .csv name."""
    compressed = path.with_suffix(".csv.gz")
    compressed.write_bytes(gzip.compress(path.read_bytes()))
    path.unlink()
    return compressed


def test_gzipped_sources_convert_end_to_end(tmp_path, sources, progress):
    """open_source_file is unit-tested, but nothing proved a .csv.gz reached the database."""
    database = tmp_path / "ccrs.sqlite3"
    compressed = SourceFiles(
        crashes=tuple(gzipped(path) for path in sources.crashes),
        parties=tuple(gzipped(path) for path in sources.parties),
        injured=tuple(gzipped(path) for path in sources.injured),
    )

    convert(compressed, database, progress=progress)

    assert rows(database, "SELECT COUNT(*) FROM crashes") == [(2,)]
    assert rows(database, "SELECT COUNT(*) FROM parties") == [(3,)]
    assert rows(database, "SELECT COUNT(*) FROM vehicles") == [(3,)]
    assert rows(database, "SELECT COUNT(*) FROM injured_witness_passengers") == [(2,)]


def test_a_gzipped_file_still_named_csv_converts(tmp_path, sources, progress):
    """Compression is sniffed from the bytes, so the wrong extension is not fatal."""
    database = tmp_path / "ccrs.sqlite3"
    misnamed = sources.crashes[0]
    misnamed.write_bytes(gzip.compress(misnamed.read_bytes()))

    convert(SourceFiles(crashes=(misnamed,)), database, progress=progress)

    assert rows(database, "SELECT COUNT(*) FROM crashes") == [(2,)]


def test_a_gzipped_source_is_logged_under_its_own_name(tmp_path, sources, progress):
    database = tmp_path / "ccrs.sqlite3"
    compressed = gzipped(sources.crashes[0])

    convert(SourceFiles(crashes=(compressed,)), database, progress=progress)

    logged = rows(
        database,
        f"SELECT source_file, year_label FROM metadata WHERE record_type = '{FILE_LOAD_RECORD}'",
    )
    assert logged == [("crashes_2025.csv.gz", "2025"), ("crashes_2025.csv.gz", "2025")]


def test_main_reports_a_truncated_gzip_without_a_traceback(tmp_path, capsys):
    source = write_source_file(tmp_path, "crashes", [a_crash(1)])
    compressed = source.with_suffix(".csv.gz")
    compressed.write_bytes(gzip.compress(source.read_bytes())[:-8])
    source.unlink()
    database = tmp_path / "out.sqlite3"

    exit_code = main(["--crashes", str(compressed), "--output-file", str(database)])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert (
        "error: Compressed file ended before the end-of-stream marker was reached" in captured.err
    )
    assert "Traceback" not in captured.err
    assert not database.exists()


def test_main_reports_a_corrupt_gzip_without_a_traceback(tmp_path, capsys):
    """Corruption inside the deflate stream raises zlib.error, not EOFError.

    Truncation cuts the footer and surfaces as EOFError; a flipped bit in the
    deflate block header surfaces as zlib.error instead, which is neither an
    OSError nor a ValueError. The flip lands just past the ten-byte gzip
    header: mid-stream flips can decompress to garbage and fail only the CRC
    check, which is a BadGzipFile and already handled.
    """
    source = write_source_file(tmp_path, "crashes", [a_crash(number) for number in range(1, 500)])
    compressed = source.with_suffix(".csv.gz")
    corrupted = bytearray(gzip.compress(source.read_bytes()))
    corrupted[30] ^= 0xFF
    compressed.write_bytes(bytes(corrupted))
    source.unlink()
    database = tmp_path / "out.sqlite3"

    exit_code = main(["--crashes", str(compressed), "--output-file", str(database)])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "error: " in captured.err
    assert "Traceback" not in captured.err
    assert not database.exists()


def test_convert_refuses_to_overwrite_an_existing_database(tmp_path, sources, progress):
    database = tmp_path / "ccrs.sqlite3"
    database.write_text("not really a database", encoding="utf-8")

    with pytest.raises(FileExistsError, match="already exists"):
        convert(sources, database, progress=progress)

    assert database.read_text(encoding="utf-8") == "not really a database"


def test_convert_does_not_overwrite_a_destination_created_during_conversion(
    tmp_path, sources, progress, monkeypatch
):
    database = tmp_path / "ccrs.sqlite3"
    real_link = os.link

    def create_destination_before_link(source, destination):
        database.write_text("created concurrently", encoding="utf-8")
        real_link(source, destination)

    monkeypatch.setattr(os, "link", create_destination_before_link)

    with pytest.raises(FileExistsError):
        convert(sources, database, progress=progress)

    assert database.read_text(encoding="utf-8") == "created concurrently"
    assert list(tmp_path.glob(".*partial")) == []


def test_convert_cleans_up_when_publication_fails(tmp_path, sources, progress, monkeypatch):
    database = tmp_path / "ccrs.sqlite3"

    def fail_to_link(source, destination):
        raise OSError("publication failed")

    monkeypatch.setattr(os, "link", fail_to_link)

    with pytest.raises(OSError, match="publication failed"):
        convert(sources, database, progress=progress)

    assert not database.exists()
    assert list(tmp_path.glob(".*partial")) == []


def test_convert_does_not_replace_a_dangling_destination_symlink(tmp_path, sources, progress):
    database = tmp_path / "ccrs.sqlite3"
    target = tmp_path / "missing-target.sqlite3"
    try:
        database.symlink_to(target)
    except OSError as error:
        pytest.skip(f"cannot create symlinks on this platform: {error}")

    with pytest.raises(FileExistsError):
        convert(sources, database, progress=progress)

    assert database.is_symlink()
    assert not target.exists()
    assert list(tmp_path.glob(".*partial")) == []


def test_a_missing_source_file_is_caught_before_any_loading(tmp_path, sources, progress):
    """A typo in the third filename should not cost two files' worth of loading."""
    database = tmp_path / "ccrs.sqlite3"
    broken = SourceFiles(
        crashes=sources.crashes,
        parties=sources.parties,
        injured=(tmp_path / "typo.csv",),
    )

    with pytest.raises(FileNotFoundError, match=r"typo\.csv: no such file"):
        convert(broken, database, progress=progress)

    assert progress.getvalue() == ""
    assert not database.exists()


def test_every_unreadable_source_is_reported_at_once(tmp_path, progress):
    missing = tmp_path / "crashes_2025.csv"
    a_directory = tmp_path / "parties_2025.csv"
    a_directory.mkdir()

    with pytest.raises(FileNotFoundError) as failure:
        convert(
            SourceFiles(crashes=(missing,), parties=(a_directory,)),
            tmp_path / "out.sqlite3",
            progress=progress,
        )

    assert "no such file" in str(failure.value)
    assert "is a directory" in str(failure.value)


def test_a_failed_run_leaves_no_partial_database(tmp_path, progress):
    """A half-written file sitting at the destination would block every retry."""
    broken = tmp_path / "crashes_2025.csv"
    broken.write_text("Collision Id,SomethingNew\r\n1,x\r\n", encoding="utf-8")
    database = tmp_path / "ccrs.sqlite3"

    with pytest.raises(ValueError, match="unrecognized headers"):
        convert(SourceFiles(crashes=(broken,)), database, progress=progress)

    assert not database.exists()
    assert list(tmp_path.glob(".*partial")) == []


def test_a_stale_partial_file_is_not_deleted_by_a_new_conversion(tmp_path, sources, progress):
    database = tmp_path / "ccrs.sqlite3"
    stale_partial = tmp_path / ".ccrs.sqlite3.partial"
    stale_partial.write_text("left over", encoding="utf-8")

    convert(sources, database, progress=progress)

    assert rows(database, "SELECT COUNT(*) FROM crashes") == [(2,)]
    assert stale_partial.read_text(encoding="utf-8") == "left over"


def test_convert_rejects_empty_source_collections(tmp_path, progress):
    database = tmp_path / "empty.sqlite3"

    with pytest.raises(ValueError, match="at least one source file"):
        convert(SourceFiles(), database, progress=progress)

    assert not database.exists()


def test_crashes_load_before_the_tables_that_reference_them(tmp_path, sources):
    order = [path.name for _, path in sources.in_load_order()]

    assert order == [
        "crashes_2025.csv",
        "parties_2025.csv",
        "injuredwitnesspassengers_2025.csv",
    ]


def test_main_converts_end_to_end(tmp_path, sources, capsys):
    database = tmp_path / "out.sqlite3"

    exit_code = main(
        [
            "--crashes",
            str(sources.crashes[0]),
            "--parties",
            str(sources.parties[0]),
            "--output-file",
            str(database),
        ]
    )

    assert exit_code == 0
    assert rows(database, "SELECT COUNT(*) FROM parties") == [(3,)]
    assert "wrote" in capsys.readouterr().err


def test_main_reports_a_failure_without_a_traceback(tmp_path, capsys):
    missing = tmp_path / "crashes_2025.csv"

    exit_code = main(["--crashes", str(missing), "--output-file", str(tmp_path / "out.sqlite3")])

    assert exit_code == 1
    assert "error:" in capsys.readouterr().err


def test_directory_mode_discovers_and_converts(tmp_path, capsys):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_source_file(data_dir, "crashes", [a_crash(100), a_crash(200)])
    write_source_file(data_dir, "parties", [a_party(1, 100), a_party(2, 200)])
    write_source_file(data_dir, "injuredwitnesspassengers", [a_person(10, 100)])
    database = tmp_path / "ccrs.sqlite3"

    exit_code = main(["--output-file", str(database), str(data_dir)])

    assert exit_code == 0
    assert rows(database, "SELECT COUNT(*) FROM crashes") == [(2,)]
    assert rows(database, "SELECT COUNT(*) FROM parties") == [(2,)]
    assert rows(database, "SELECT COUNT(*) FROM injured_witness_passengers") == [(1,)]


def test_directory_mode_reports_nonexistent_directory(tmp_path, capsys):
    exit_code = main([str(tmp_path / "nope"), "--output-file", str(tmp_path / "out.sqlite3")])

    assert exit_code == 1
    assert "not a directory" in capsys.readouterr().err


def test_strict_reaches_the_loader(tmp_path, capsys):
    path = write_source_file(tmp_path, "crashes", [a_crash(1)])
    with path.open("a", newline="", encoding="utf-8") as source_file:
        source_file.write("3,extra,fields\r\n")

    exit_code = main(
        ["--crashes", str(path), "--output-file", str(tmp_path / "out.sqlite3"), "--strict"]
    )

    assert exit_code == 1
    assert "row has 3 fields" in capsys.readouterr().err
