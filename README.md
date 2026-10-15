# CCRS-to-SQLite

Convert California Crash Reporting System (CCRS) CSV exports into a SQLite
database.

The CCRS dataset is published at <https://data.ca.gov/dataset/ccrs> as three
CSVs per year — crashes, parties, and injured/witness/passengers — updated
daily and released into the public domain. This tool cleans them (ISO dates,
real integers and booleans, `NULL` for empty strings, whitespace stripped)
and loads them into one typed, indexed, queryable database.

It is the successor to [SWITRS-to-SQLite][switrs], which stopped being useful
when SWITRS access was disabled in 2025. The schema is designed fresh for
CCRS and is **not** compatible with the SWITRS database format.

[switrs]: https://github.com/agude/SWITRS-to-SQLite

## Status

Pre-release. Both directory mode and explicit-file mode work; conversion of
all eleven published years (19M rows, 4.8 GB CSV) completes in about 22
minutes with one skipped row. The schema is documented below and is not frozen
until v1.0; see `CHANGELOG.md` for what has landed.

## Installation

```bash
pip install ccrs-to-sqlite
```

The package has no runtime dependencies beyond the standard library. It needs
SQLite 3.37.0 or newer for `STRICT` tables. An older library is refused before
any table is created or any row is loaded.

## Downloading the data

The dataset is at <https://data.ca.gov/dataset/ccrs>. Each year has three
files — crashes, parties, and injuredwitnesspassengers — published as CSVs
and updated daily. All are public domain.

1. Open <https://data.ca.gov/dataset/ccrs>.
2. Click the year you want (e.g. "Crashes 2025") to reach its resource page.
3. Click **Download** on the resource page to get the CSV.
4. Repeat for the matching parties and injuredwitnesspassengers files.
5. Put all the CSVs in one directory, keeping the original filenames
   (`crashes_2025.csv`, `parties_2025.csv`,
   `injuredwitnesspassengers_2025.csv`).

Downloading all eleven years (2016–2026) gives 33 files totalling about
4.8 GB. There is no bulk download; each file is a separate click. A
`download` subcommand hitting the CKAN API is planned for a future release.

## Usage

Point the tool at the directory of CSVs:

```bash
ccrs_to_sqlite ccrs_data/ -o ccrs.sqlite3
```

Directory mode discovers files named `{crashes,parties,injuredwitnesspassengers}_YYYY.csv[.gz]`,
groups them by year, requires a complete triple (all three file kinds) for
each year, and loads every complete year into one database. Incomplete years
are warned about and skipped.

To load specific files instead of a directory:

```bash
ccrs_to_sqlite \
    --crashes crashes_2025.csv \
    --parties parties_2025.csv \
    --injured injuredwitnesspassengers_2025.csv \
    -o ccrs.sqlite3
```

Each flag is repeatable, so several years can go into one database. The two
modes are mutually exclusive.

`.csv.gz` files are accepted anywhere a `.csv` is; compression is detected
from the file's contents, not its name.

| Flag | Does |
|---|---|
| `-o`, `--output-file` | database to create (default `ccrs.sqlite3`) |
| `--strict` | treat malformed rows as fatal instead of skipping them |
| `--parse-error` | `strict`, `ignore`, or `replace` for undecodable bytes |
| `--version` | print the version |

An existing output path is never overwritten. The database is built beside it
under a temporary name, then published with a hard link after conversion
completes. This also protects a destination created during conversion. The
temporary file is removed if conversion or publication fails. Filesystems that
do not support hard links cannot publish the database and return an error.

The converter is importable, too:

```python
from pathlib import Path
from ccrs_to_sqlite.main import SourceFiles, convert

convert(
    SourceFiles(crashes=(Path("crashes_2025.csv"),)),
    Path("ccrs.sqlite3"),
)
```

## Schema

Eight `STRICT` tables, all column names snake_case:

| Table | Grain |
|---|---|
| `crashes` | one row per crash, keyed by `collision_id` |
| `parties` | one row per party, keyed by `party_id` |
| `vehicles` | one row per vehicle, 0–2 per party, keyed by `(party_id, vehicle_number)` |
| `injured_witness_passengers` | one row per injured person, witness, or passenger |
| `crash_special_conditions` | one row per value in `crashes.special_condition` |
| `party_special_information` | one row per value in `parties.special_information` |
| `party_other_associate_factors` | one row per value in `parties.other_associate_factor` |
| `metadata` | a log of the load; see below |

The last three exist because those source columns hold a slash-separated
list, which makes the obvious query quietly wrong. Ask them, not the raw
column:

```sql
-- 55,640 parties in the 2025 file, not the 10,188 an equality test finds
SELECT COUNT(*) FROM party_other_associate_factors
WHERE other_associate_factor = 'VC SECTION VIOLATED';
```

The raw columns are untouched and still say exactly what the source said, so
nothing that read them before reads differently now.

`PRAGMA user_version` holds the schema version, so a consumer can check the
file's shape without introspecting it. That is a different question from
`metadata.converter_version`, which records which release wrote the file.

Notable conversions:

- `Crash Date Time` becomes `crash_date` (`YYYY-MM-DD`) and `crash_time`
  (`HH:MM:SS`), and `NotificationDate` splits the same way. `PreparedDate`,
  `ReviewedDate`, `CreatedDate` and `ModifiedDate` become ISO datetimes in
  one column. ISO text sorts correctly and works with SQLite's date
  functions.
- **Times are resolved from two source columns, not one.** See below — this
  is the one place the converter does more than translate a single cell.
- `True`/`False` become `INTEGER` 0/1, and empty stays `NULL`. Fields that
  look boolean but are not — `hit_run` (`F`/`M`), `dispatch_notified`
  (`Yes`/`No`/`NotApplicable`) — stay `TEXT`.
- Both the code and the description columns are kept, as the source ships
  them.
- **Each road condition column becomes two.** `Road Condition 1` reads as a
  code optionally joined to free text by `" - "`, so it fills
  `road_condition_1` and `road_condition_1_detail`; `Road Condition 2` does
  the same. See the caveats below for why that separator is a code/description
  pair rather than the list it resembles.
- The two inline vehicle groups on a party row become rows in `vehicles`.
  `make_raw` is the source string; `make` is the normalized maker name, and
  is `NULL` when the make map does not cover the string. The map covers 96.7%
  of vehicle rows across all published years, over 86 makers. It has to carry
  two conventions: the later years use NCIC codes (`TOYT`), the earlier ones a
  plain truncation (`TOYO`), and `TOYO` alone is 498,501 rows.
- Colour works the same way but resolves into **three** columns: `color_raw`
  verbatim, plus `color` and `color_secondary`. 2.1% of source values name two
  tones — `BLK/WHI`, 11,153 rows, is a patrol car — so a single column would
  have had to flatten them, losing the only interesting thing about those
  rows, or drop them, undercounting black and white vehicles by six figures.
  The map covers **99.75%** of vehicle rows over 29 colours.

  `color` is **the first colour listed, not the primary colour.** The source
  looks like it has a primary/secondary convention until the mirrored pairs
  are counted: `BLK/WHI` outnumbers `WHI/BLK` 11,153 to 3,603, but `BLK/GRY`
  and `GRY/BLK` are 1,061 to 1,058. Shades stay distinct — `DBL` is dark blue,
  not blue — because the source means something by the distinction, and
  collapsing it is a `CASE` a consumer can write but cannot undo. `UNK`, `OTH`
  and `MUL` ("several", without saying which) name no colour and stay `NULL`,
  for the same reason `UNKNOWN` is not a vehicle make.
- `vehicle_number` is which source column group the row came from, not an
  ordinal over the party's vehicles. An empty first group is skipped, so a
  party carrying only `Vehicle2*` columns would get one row numbered 2 and no
  row numbered 1. Density is therefore not guaranteed — though across all
  published years, no such party exists: every one of the 9.2M vehicle rows
  is dense.

Foreign keys are declared and indexed, but deliberately not enforced —
`PRAGMA foreign_keys` is off, which is SQLite's default. Reports straddling a
year boundary genuinely put a party in one file and its crash in another, so
enforcement would reject valid rows; the orphans are counted and reported
instead. The declarations are there so tools can read the relationships out of
the file:

| Child | Parent |
|---|---|
| `parties.collision_id` | `crashes.collision_id` |
| `vehicles.party_id` | `parties.party_id` |
| `vehicles.collision_id` | `crashes.collision_id` |
| `injured_witness_passengers.collision_id` | `crashes.collision_id` |

A person is linked to their party by `(collision_id, party_number)`, which
both tables index. **That pair is not unique**, so the join can fan out:
measured across all eleven published years, 42 pairs are claimed by two
`parties` rows each (85 rows in ~9M). It is a fifth foreign key that cannot be
declared for the same reason — SQLite requires a unique parent.

In practice the join is reliable enough to use and too lossy to trust blindly:
every `parties` row has a `party_number`, so it never silently drops a person,
but an aggregate over it will occasionally double-count one. `party_id` is the
only truly unique handle on a party.

### How times of day are resolved

CCRS answers "when did this happen" twice, and neither answer alone is right.

`Crash Date Time` is a merged DateTime, but the data dictionary defines it as
*"the date when the collision occurred (YYYYMMDD)"* — a date. The time it also
carries is undocumented, and reads midnight on every row where no time was
recorded. The field the dictionary actually defines as the time of the crash
is a separate four-character 24-hour string, shipped as
`Crash Time Description`, whose marker for an unknown time is `2500`.

So `crash_time` is resolved from both:

1. use `Crash Time Description` when it holds a real clock reading;
2. otherwise fall back to the time in `Crash Date Time`, unless that is
   midnight;
3. otherwise `NULL`.

Measured across all published years, out of 4,591,340 crashes:

| Case | Rows | Resolved to |
|---|---|---|
| both sources agree | 4,537,311 | that time |
| merged column is a midnight placeholder, description has the time | 4,644 | the description |
| both hold real times that differ | 1,787 | the description |
| description unusable (`2500` and friends), merged column has a real time | 487 | the merged column |
| neither recorded a time | 47,111 | `NULL` |

Reading the merged column alone would have asserted midnight for the 4,644
crashes in the second row plus every one of the 47,111 that recorded no time
at all, making `00:00:00` the most common time in the database by a wide
margin. Reading only the description would have thrown away the 487 rows it
has no answer for.

Both failure modes are concentrated in recent years: 2025 alone accounts for
3,190 of the 4,644 placeholder rows and 1,605 of the 1,787 disagreements. A
converter built and validated against one year would have been tuned almost
entirely by that year's quirks.

Both inputs are kept raw beside the resolved column, so every value the
resolver settled on stays auditable — the same arrangement as `make_raw` and
`make`:

| Column | Holds |
|---|---|
| `crash_time` | the resolved time, `NULL` when neither source named one |
| `crash_time_description` | `Crash Time Description` as it came, padded to four digits |
| `crash_time_merged` | the time half of `Crash Date Time`, including its midnights |

Keeping only the description would half-build the audit trail: `crash_date`
takes only the date half of the merged column, so the merged *time* would
survive nowhere. Find the rows where the two disagree with
`WHERE crash_time <> crash_time_merged`.

That also means **`crash_date || ' ' || crash_time` is not a source value.**
On the 1,787 rows where the two sources hold different real times, the
concatenation names a moment neither of them stated.

`notification_date` / `notification_time` / `notification_time_merged` work
identically; those are the only two such pairings in the dataset.

### `metadata`

A log with two kinds of row, told apart by `record_type`:

| `record_type` | Fills |
|---|---|
| `file_load` | `source_file`, `year_label`, `rows_read`, `rows_loaded`, `rows_skipped` |
| `orphan_count` | `orphan_rows` — a property of the finished database, not of any one file |

Both fill `table_name`, `converter_version`, and `loaded_at_utc`. That last
one is UTC; every other timestamp in the database is California local time,
as the source supplies it. `record_type`, `table_name`, `converter_version`
and `loaded_at_utc` are `NOT NULL`, and `record_type` carries a `CHECK` naming
the two values, so `.schema` describes the table without reference to this
README.

There is one `file_load` row per table filled, not per file — a parties file
logs two, one for `parties` and one for `vehicles`. On the `vehicles` row,
`rows_read` counts the parties rows it was derived from, since vehicles are
never read directly, and `rows_skipped` counts parties kept whose inline
vehicle columns would not convert.

### Caveats worth knowing before you query

Measured across all 4,591,340 published crashes:

- **31.0% of crashes have no coordinates** (1,423,619). Any map or spatial
  aggregate silently covers about two thirds of the data. This is worse than
  it looks from a recent year alone — 2025 is 22.3%, so coverage has been
  improving and the older years drag the total down.
- **3,281 longitudes are positive**, i.e. sign-flipped into the eastern
  hemisphere, and 9,276 fall outside a California bounding box altogether.
  Both are stored as they came.
- **`crash_time` is `NULL` on 47,111 rows** (1.03%) because no time was
  recorded for them. That is deliberate — see the section below.
- **`is_deleted` is false on every row**, confirmed across all 4.6M. The
  published files carry only the current version of each report, so the
  column is present for fidelity and tells you nothing.
- **Four more columns carry less than their name promises.** All four are
  kept for fidelity, and all four counts are over every published row rather
  than a sample:
  - **`is_attachments_mailed` is empty on all 4,606,867 crashes.** Never
    once true. It is a column heading with no data behind it.
  - **`vehicles.is_towed` is empty on every row that came from a party's
    *second* vehicle group** — 0 of 9,082,293. The first group's `is_towed`
    is populated normally, so this is an asymmetry between the two inline
    groups, not a dead column: read it only where `vehicle_number = 1`.
  - **`city_is_active` is true on all but 59 rows** and is never false.
  - **`is_at_fault` is a flag, not a boolean, in ten of eleven years.** It
    is `True` or empty; `False` appears on 82,958 of 9,082,293 party rows,
    and **81,034 of those are 2021 alone**, with a smaller run in 2020.
    2016, 2022, 2025 and 2026 have none at all. So `WHERE is_at_fault = 0`
    looks like a working filter and silently returns something close to a
    2021-only sample. Treat `NULL` as "not flagged at fault", and do not
    read `False` as a populated negative.
- **`number_injured` and `number_killed` can be negative.** Two rows each
  hold `-1` in the 2025 file. Stored as they came.
- **`total_lanes` and `thru_lanes` contain speed limits.** 772 rows put more
  than twelve lanes in `total_lanes`, including 275 rows of exactly `65`.
  Sanity-bound them before averaging.
- **Three columns are slash-separated lists**, so an equality test against the
  raw column undercounts and a `LIKE` overcounts. Each has a junction table;
  query that instead. `special_condition` carries 18 values with more than one
  on 6.2%–8.0% of non-empty cells in every year;
  `parties.special_information` carries six, on 0.1%; and
  `parties.other_associate_factor` uses *both* conventions at once — a slash
  list, whose elements may themselves be a `" - "` code/detail pair such as
  `VC SECTION VIOLATED - 21658(a)`. That last one is why its junction table
  has a third column, and why an equality test on the raw column finds 10,188
  of the 55,640 parties that name it.
- **The road conditions are not multi-valued**, though they look it. Each
  source column reads as a code joined to free text by `" - "`, so each fills
  two columns here: `road_condition_1` with one of eight values, and
  `road_condition_1_detail` with the officer's elaboration, almost always of
  `OTHER*`. Group on the first, read the second. Of the 1,565,600 separated
  values, 1,558,345 simply repeated themselves (`NO UNUSUAL CONDITIONS - NO
  UNUSUAL CONDITIONS`) and collapse to one value with a `NULL` detail; not one
  paired two *different* domain values. `road_condition_2` is the column CHP
  ships for a genuine second condition, and it is populated on 22,066 rows.
- **`crash_time_description` is not guaranteed to be four characters.** Values
  it can read as a clock reading are normalized to four digits; anything else
  — free text like `UNK` — would be kept exactly as it came. No published row
  is anything else: all 4,591,338 non-empty values are four digits, including
  the `2500` unknown-time marker. Filter on `length(...) = 4` if you want to
  stay safe against a future file, but it currently removes nothing.
- Rows whose values do not fit their column are skipped and counted, not
  silently nulled. `metadata.rows_skipped` says how many, per file and table,
  and each one printed a warning naming its line. Across all eleven years
  that is **one row in 19,096,894** — a single party row with two extra
  fields, from an unquoted comma in free text.

Indexes cover the documented relationships plus the three columns worth
filtering a crash on — `crash_date`, `city_code` and `county_code` — but not
every column you might filter on. The two place indexes are there because
"crashes in Oakland" is the canonical question for this dataset and was a full
scan; on the 2025 file they cost 1.0% of the database and take an equality
lookup from 145ms to under half a millisecond. Adding your own is one
statement against a local file, and the semver policy below does not treat
that as a schema change.

## Development

```bash
just sync           # install the committed dependency lockfile
just hooks-install  # install the pre-commit hook (once per clone)
just check          # lint + type-check + test + package validation
```

`just --list` shows every recipe. See `AGENTS.md` for repo conventions.

`just lock` and `just deps-update` are the only recipes that intentionally
change the dependency lockfile. Releases use `just release`; the GitHub
workflow publishes the exact distributions validated by CI.

## Versioning

From v1.0 the schema is frozen: anything that changes the data stored for
input that already converted waits for the next major release. Renaming a
column, retyping one, or changing how a value is normalized all count.

Apply that rule to existing data tables and values, rather than comparing
database bytes: provenance timestamps naturally change on each conversion.
Retaining a raw value makes normalization auditable; it does not exempt a
change to the normalized value from this policy.

| Change after v1.0 | Release treatment |
|---|---|
| Map a previously unmapped make or colour, changing NULL to a value | Major: existing input produces a different stored value. |
| Correct an existing mapping | Major: queries against the normalized value change. |
| Accept input that previously made the entire conversion fail | Minor, provided successful existing conversions keep their tables and values. |
| Load rows that were previously skipped during a successful conversion | Major: existing input produces different rows. |
| Add a lookup table or analytical view without changing existing tables, values, or view definitions | Minor: it provides an additional query interface. |
| Fix diagnostics or output-file handling without changing successful conversions' data | Patch, provided existing CLI invocations remain valid. |

Breaking an existing CLI invocation also requires a major release. Removing
or changing an existing analytical view's output is a major change.

Three things deliberately do not count, because they change how the database
is reached rather than what it already said:

- adding or removing an index
- `PRAGMA user_version`, which is bumped precisely so consumers can see a
  schema change coming
- adding a whole new table or view, as long as every existing table keeps every
  column it had, holding what it held. A query written against the old
  schema returns the same rows it always did; a table or view it has never
  heard of cannot change that. Removing or repurposing a table is a different
  matter and is a major release.

That third carve-out is written down because leaving it ambiguous is the
expensive option. The junction tables above are exactly the case: they were
nearly deferred past the freeze, which under a strict reading would have
meant they could never ship without a major version, which in practice means
never.

Without that carve-out, noticing a missing index a year after release would
force a major version, which is a good way to guarantee the index never gets
added.

## License

CC0-1.0. See `LICENSE.md`.

The CCRS source data is public domain and is not covered by this license
either.
