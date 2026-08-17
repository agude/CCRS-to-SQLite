"""Golden test: convert the sample files and compare against the checked-in snapshot.

The sample in ``tests/data/golden/`` is a deterministic extract from the real
source CSVs, covering NULLs, witnesses, two-vehicle parties, the ragged row,
two-tone colors, unmapped makes, multi-valued road conditions, and multiple
years.  ``expected.sql`` is the SQL dump of the correct conversion.

To regenerate the sample after a source data update::

    python scripts/extract_test_rows.py /path/to/ccrs-data

To regenerate the snapshot after an intentional schema or converter change::

    just golden-snapshot
"""

from __future__ import annotations

import io
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ccrs_to_sqlite.main import SourceFiles, convert
from ccrs_to_sqlite.schema import ALL_TABLES, METADATA

GOLDEN_DIR = Path(__file__).parent / "data" / "golden"
EXPECTED_SQL = GOLDEN_DIR / "expected.sql"


def _sql_value(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def _dump_data(connection: sqlite3.Connection) -> str:
    """Every data table, ordered by its primary key so the dump is stable.

    Driven from the schema rather than a list written out here: a table added
    to the schema and forgotten in this function would be a table the golden
    test silently stops covering. `metadata` is the one exclusion, because it
    records the wall-clock time of the load and can never match a snapshot.
    """
    lines: list[str] = []
    for table in ALL_TABLES:
        if table is METADATA:
            continue

        order = ", ".join(table.primary_key) or table.column_names[0]
        rows = connection.execute(f"SELECT * FROM {table.name} ORDER BY {order}").fetchall()
        for row in rows:
            values = ", ".join(_sql_value(v) for v in row)
            lines.append(f"INSERT INTO {table.name} VALUES ({values});")
        lines.append("")

    return "\n".join(lines)


@pytest.fixture
def golden_database(tmp_path: Path) -> Path:
    db = tmp_path / "golden.sqlite3"
    sources = SourceFiles(
        crashes=(GOLDEN_DIR / "crashes.csv",),
        parties=(GOLDEN_DIR / "parties.csv",),
        injured=(GOLDEN_DIR / "injuredwitnesspassengers.csv",),
    )
    convert(sources, db, progress=io.StringIO())
    return db


def test_golden_output_matches_snapshot(golden_database: Path) -> None:
    with closing(sqlite3.connect(golden_database)) as con:
        actual = _dump_data(con)

    expected = EXPECTED_SQL.read_text(encoding="utf-8")
    assert actual == expected, (
        "golden output differs from snapshot; if the change is intentional, run: just golden-snapshot"
    )


def test_golden_row_counts(golden_database: Path) -> None:
    with closing(sqlite3.connect(golden_database)) as con:
        counts = {
            table: con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in (
                "crashes",
                "parties",
                "vehicles",
                "injured_witness_passengers",
                "crash_special_conditions",
                "party_special_information",
                "party_other_associate_factors",
            )
        }

    assert counts == {
        "crashes": 33,
        "parties": 63,
        "vehicles": 70,
        "injured_witness_passengers": 76,
        "crash_special_conditions": 2,
        "party_special_information": 63,
        "party_other_associate_factors": 63,
    }


def test_golden_repeated_road_condition_has_no_detail(golden_database: Path) -> None:
    """`X - X` duplicates the code instead of naming a second road condition."""
    with closing(sqlite3.connect(golden_database)) as con:
        road_condition = con.execute(
            "SELECT road_condition_1, road_condition_1_detail FROM crashes "
            "WHERE collision_id = 4550253"
        ).fetchall()

    assert road_condition == [("NO UNUSUAL CONDITIONS", None)]


def test_golden_associate_factors_keep_their_statute(golden_database: Path) -> None:
    """The sample carries the code/detail case; the list case is covered in test_load.

    No party in the sample names two factors, because the sample was curated
    before this table existed and regenerating it needs all 33 source files.
    """
    with closing(sqlite3.connect(golden_database)) as con:
        with_statute = con.execute(
            "SELECT COUNT(*) FROM party_other_associate_factors "
            "WHERE other_associate_factor = 'VC SECTION VIOLATED' "
            "AND other_associate_factor_detail IS NOT NULL"
        ).fetchone()[0]

    assert with_statute >= 1


def test_golden_ragged_row_is_skipped(golden_database: Path) -> None:
    """The ragged row (party 14105771, crash 4649436) has 50 fields and is skipped."""
    with closing(sqlite3.connect(golden_database)) as con:
        party = con.execute("SELECT COUNT(*) FROM parties WHERE party_id = 14105771").fetchone()[0]
        assert party == 0

        crash_parties = con.execute(
            "SELECT COUNT(*) FROM parties WHERE collision_id = 4649436"
        ).fetchone()[0]
        assert crash_parties == 0


def test_golden_witnesses_have_null_party_number(golden_database: Path) -> None:
    with closing(sqlite3.connect(golden_database)) as con:
        witnesses = con.execute(
            "SELECT party_number, is_witness_only FROM injured_witness_passengers "
            "WHERE is_witness_only = 1"
        ).fetchall()

    assert len(witnesses) >= 1
    for party_number, _ in witnesses:
        assert party_number is None


def test_golden_two_vehicle_parties_exist(golden_database: Path) -> None:
    with closing(sqlite3.connect(golden_database)) as con:
        two_vehicle = con.execute(
            "SELECT COUNT(*) FROM (SELECT party_id FROM vehicles GROUP BY party_id HAVING COUNT(*) = 2)"
        ).fetchone()[0]

    assert two_vehicle >= 1
