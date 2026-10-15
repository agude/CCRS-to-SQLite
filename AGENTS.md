# AGENTS.md

Instructions for AI coding assistants working in this repo.

## Project

`ccrs-to-sqlite` converts California Crash Reporting System (CCRS) CSV
exports from <https://data.ca.gov/dataset/ccrs> into a SQLite database.

It is the successor to `switrs-to-sqlite` (SWITRS access was disabled in
2025) and is **not** backwards compatible with the SWITRS database format.

The design rationale lives in the code that implements it: read the module
docstring of `schema.py` before changing the schema and of `converters.py`
before changing a converter. `README.md` carries the source-data quirks and
the measured counts behind them. There is no separate design document —
earlier revisions referred to a `plan.md` that was never tracked in git.

Status: milestones v0.1.0 and v0.2.0 are complete. Named source files and
whole directories both convert into the full schema, the make and colour maps
are seeded and measured against all eleven published years, and the golden
test pins an end-to-end conversion. The next target is the v1.0.0 schema
freeze.

## Schema changes

The schema freezes at v1.0 and is the deliverable. `tests/data/schema.sql` is
a snapshot of the exact DDL; a rename or a retype fails
`test_the_schema_matches_the_checked_in_snapshot` and nothing else. When the
change is deliberate, run `just schema-snapshot`, review the diff, and bump
`SCHEMA_VERSION` in `schema.py` in the same commit.

## Archetype

Python package (see the project-standards skill,
`references/python-package.md`).

Zero runtime dependencies by design: `csv` and `sqlite3` from the standard
library handle the data volume. Do not add a runtime dependency without a
measured reason.

## Tooling

| Verb | Does |
|---|---|
| `just lock` | resolve and write the committed lockfile |
| `just sync` | install the committed lockfile |
| `just deps-update [PACKAGE=name]` | deliberately update dependencies |
| `just lint` | ruff check + format check (read-only) |
| `just format` | ruff format + fix |
| `just type-check` | mypy strict over `src/` and `tests/` |
| `just test` | pytest with coverage |
| `just build` | build the wheel and sdist |
| `just package-check` | validate built distributions in isolation |
| `just check` | full gate: lint + type-check + test + package-check |
| `just release` | validate, tag, and publish through the release helper |
| `just hooks-install` | install the pre-commit hook once per clone |

## Data

`tmp_data/` holds full-year source CSVs (gigabytes) and is gitignored.
Re-download from <https://data.ca.gov/dataset/ccrs>. Small deterministic
samples for the golden test belong in `tests/data/` and are tracked.

## Known exceptions

- **`requires-python = ">=3.11"`.** The standard floor is the oldest non-EOL
  CPython, which is 3.11 under the current policy. This package starts at
  3.11 because 3.10 goes EOL before the package reaches v1.0, so supporting
  it would mean claiming a version the matrix drops within months.
