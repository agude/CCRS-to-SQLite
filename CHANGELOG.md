# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog][keepachangelog], and this project
adheres to [Semantic Versioning][semver].

[keepachangelog]: https://keepachangelog.com/en/1.1.0/
[semver]: https://semver.org/spec/v2.0.0.html

## [Unreleased]

### Added

- Tested SQL preparation for maps, COVID comparisons, DST weekday matching,
  and recorded pedestrian-person evidence. Full-data acceptance remains open.
- A read-only snapshot validator that records source fingerprints and checks
  schema, provenance counts, CSV records, integrity, and foreign keys.
- A read-only source profiler, `scripts/profile_sources.py`, that reports
  headers, converter outcomes, leading-zero spellings, bounded category
  values, and make/colour coverage for CCRS CSV and gzip files. It examines
  1,000 records per file unless `--limit` or `--full` is given. It does not
  hash files or establish source identity or completeness.
- Repo scaffolding: uv + hatchling packaging, ruff, mypy strict, pytest with
  a 90% coverage gate, a `justfile` holding the one definition of each
  check, a pre-commit hook that calls it, and CI over CPython 3.11–3.14.
- `ccrs_to_sqlite` console script and a `convert()` library function that
  read named CCRS source files into a typed SQLite database.
- `STRICT` tables throughout: `crashes`, `parties`, `vehicles`,
  `injured_witness_passengers`, the three junction tables below, and
  `metadata`. Indexes are built after the load.
- Header-driven column mapping, checked against verbatim copies of the real
  2025 header rows. Unknown and missing headers are both fatal.
- Value converters producing ISO dates and times, `INTEGER` booleans, and
  `NULL` for empty cells, with whitespace stripped everywhere.
- Times of day are resolved from both source columns that describe them —
  the merged `DateTime` and the dedicated four-character field — rather than
  read off the merged column, whose time half is midnight wherever no time
  was recorded. `crash_time` and `notification_time` are `NULL` when neither
  source names a time, instead of asserting a midnight.
- The two inline vehicle groups on a party row are lifted into `vehicles`,
  with `make_raw` kept verbatim beside a normalized `make` that is `NULL`
  when unmapped.
- Transparent `.csv.gz` support, detected from the file's contents rather
  than its name, and `--parse-error` for undecodable bytes.
- Malformed rows are skipped with a warning naming the file and line, and
  counted; `--strict` makes them fatal. A primary key supplied by two files
  is always fatal.
- Orphaned `collision_id`s are counted and reported rather than rejected.
- The output file is built under a temporary name and renamed into place on
  success; an existing database is never overwritten.

- `PRAGMA user_version` records the schema version, and `metadata.record_type`
  names which of the two kinds each log row is.
- Every source file is checked for existence and readability before any
  loading starts.
- Foreign keys are declared on all four parent/child links. They stay
  unenforced — cross-year reports would fail enforcement — but tools can now
  read the relationships out of the file rather than out of this repo.
- `crash_time_merged` and `notification_time_merged` keep the merged
  DateTime column's time half, so both inputs to a resolved time survive
  beside it. Previously only the description did, and the value the resolver
  rejected was discarded.
- `metadata` declares its invariants: `record_type`, `table_name`,
  `converter_version` and `loaded_at_utc` are `NOT NULL`, and `record_type`
  carries a `CHECK` naming its two values.
- A parties file now logs a `file_load` row for `vehicles` as well as for
  `parties`, so the provenance log names every table it filled and the count
  of parties kept without their vehicles is persisted rather than only
  printed.
- `tests/data/schema.sql` pins the exact DDL, regenerated with
  `just schema-snapshot`. A rename or a retype now fails a test.

- Vehicle colour is normalized the way makes are: `color_raw` keeps the
  source string, `color` and `color_secondary` hold the resolved names. 2.1%
  of values name two tones, so a single column would have had to flatten or
  drop them. The map covers 99.75% of vehicle rows over 29 colours; what is
  left is `UNK`, `OTH` and `MUL`, which name no colour.

- Three junction tables, one per slash-separated source column:
  `crash_special_conditions`, `party_special_information` and
  `party_other_associate_factors`. Each holds one row per value, so a
  condition can be asked about with `=` instead of a `LIKE` that overcounts
  or an equality test that undercounts. `other_associate_factor` needs a
  third column because its values carry a statute
  (`VC SECTION VIOLATED - 22107`); on the 2025 file an equality test against
  the raw column finds 10,188 of the 55,640 parties that name that factor.

  The source columns are unchanged, so this is purely additive: every query
  written against the old schema returns exactly what it did before. The cost
  is 1.5M more rows and about twenty seconds on a single-year conversion.

- Indexes on `crashes.city_code` and `crashes.county_code`. "Crashes in
  Oakland" was a full scan of every row; measured on the 2025 file the two
  indexes cost 1.35 seconds to build and 1.0% of the database, and take an
  equality lookup on either column from 145ms to under half a millisecond.
  Both are covering, so a count never touches the table.

- Each road condition column splits into a code and a `_detail` free text:
  `road_condition_1` plus `road_condition_1_detail`, and the same for
  `road_condition_2`. The `" - "` separator had been read as a list of two
  conditions; across all eleven years 1,558,345 of the 1,565,600 separated
  values just repeat themselves and none pairs two different domain values,
  so it joins a code to an officer's elaboration of it. The code half now
  groups into eight values instead of 442.

### Fixed

- Publish the finished database without overwriting a destination created
  during conversion. A failed publication removes the temporary database.
  Filesystems without hard-link support return an error.
- Punctuated times pad each half separately. `10:5` became `0105` — a
  well-formed clock reading nine hours from the truth, accepted by the
  resolver and indistinguishable downstream from a real value.
- `to_int` rejects integers outside SQLite's 64-bit range. They parsed
  cleanly and then raised `OverflowError` from `executemany`, which is not a
  `ValueError` and so escaped both the skipped-row path and the CLI's error
  handling, aborting the load with a bare traceback and no line number.
- `to_int` accepts only plain ASCII digits. `int()` reads underscore
  grouping and Unicode digits, so `1_0` silently became ten.
- `to_real` rejects non-finite values. SQLite stores a NaN as NULL, which
  made a NaN latitude indistinguishable from the 31% of crashes that have no
  coordinates; `inf` and `1e400` were stored as REAL infinities.
- A primary key repeated inside a single file is caught by the guard, with
  the explanation that already existed for the across-files case, instead of
  surfacing as a bare `UNIQUE constraint failed`.

### Changed

- `injured_wit_pass_id` is now `injured_witness_passenger_id`, matching the
  table it lives in and the treatment every other inherited name got.

### Documentation

- An audit of all 147 mapped columns against all 33 published files
  (19,161,779 rows) found no converter failure, no leading zero in any
  INTEGER column, no boolean value other than `True`/`False`/empty, and no
  missing or unexpected header in any year. The column *types* are sound.
- What it did find is documented in the README's caveats: four columns whose
  name promises more than the data carries (`is_attachments_mailed` empty on
  every row, `vehicles.is_towed` empty for every second vehicle group,
  `city_is_active` never false, and `is_at_fault` whose `False` is 98% one
  year), negative casualty counts, and speed limits entered into the
  lane-count columns. It also found the two further multi-valued columns that
  the junction tables above now cover.
- The versioning policy says explicitly that adding a whole new table is not
  a major release, as long as every existing table keeps every column it had.
  Left ambiguous, the junction tables above could not have shipped after the
  freeze at all.

### Not yet implemented

- A `download` subcommand hitting the CKAN API. The files are 33 separate
  clicks today.
