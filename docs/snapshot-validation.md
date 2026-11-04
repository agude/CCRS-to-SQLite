# Snapshot validation

`scripts/validate_snapshot.py` writes JSON evidence about an existing CCRS
SQLite database. It opens the database read-only and never rebuilds or changes
it. Source reconciliation reads the CSV or gzip files named on the command
line; it does not convert them. The JSON output path must be new and must not
name the database or a source file.

Run a source-reconciled validation with every input file used to build the
database:

```sh
uv run python scripts/validate_snapshot.py ccrs.sqlite3 \
  --source tmp_data/crashes_2025.csv \
  --source tmp_data/parties_2025.csv \
  --source tmp_data/injuredwitnesspassengers_2025.csv \
  --output validation-2025.json
```

Repeat `--source` for every loaded input across every year. The report marks
the manifest complete only when the supplied source basenames and the database
file-load metadata cover the same primary inputs. Metadata stores only source
basenames, so duplicate supplied basenames and a basename reused by multiple
loaded primary tables are ambiguous and fail validation. A missing source file
fails reconciliation.

Use DB-only mode when the source files are unavailable:

```sh
uv run python scripts/validate_snapshot.py ccrs.sqlite3 \
  --db-only --output database-check.json
```

The JSON labels this as `db_only`; it does not claim source reconciliation.
Both commands return zero on success and nonzero when validation fails. The
output path is required.

## Evidence in the report

The report records the UTC verification time, tool and expected schema
versions, Python/SQLite and machine details, database path and size, and each
supplied source path, size, SHA-256, modification time, CSV logical-record
count, and header result. It also records elapsed validation time; this does
not measure conversion performance. `acquired_at_utc` is null because the tool
cannot infer when a file was downloaded. Record acquisition dates from the
source provider or download log alongside the JSON evidence.

CSV record counts exclude the header and use Python's CSV reader. They count
logical CSV records, not newline characters; quoted fields can contain
newlines. The tool reports records whose field count differs from the header
width. It uses the loader's strict CSV parsing and field-size limit, restoring
the process-wide CSV field limit after each source. For primary source tables,
each `rows_read` must equal `rows_loaded + rows_skipped`, and width mismatches
must be accounted for by skipped rows. These checks identify count and shape
differences; they do not prove that every value converts or that each accepted
row is semantically correct. `rows_skipped` remains visible in metadata and
skipped rows are not errors by themselves.

Source reconciliation matches each supplied file to exactly one primary
`metadata.file_load` row by basename and the source type established from the
existing schema header definitions. It compares CSV logical-record count to
the primary row's `rows_read`, not `rows_loaded`, because the latter excludes
rows skipped by the converter. For parties, it also checks that the vehicles
metadata row's `rows_read` equals the parties `rows_loaded`; vehicle rows are
derived, so their `rows_read` and `rows_skipped` are not source CSV counts.
The tool does not apply the primary-table `rows_read = rows_loaded +
rows_skipped` equation to vehicles because one party can create zero, one, or
two vehicle rows.
Finally, it compares sums of metadata `rows_loaded` with the database counts
for crashes, parties, injured/witness/passengers, and vehicles. Junction-table
row totals are recorded but are not assigned an expected source-derived count
by this tool.

The schema version and table set must match the current package. Table DDL is
compared with a fresh schema from the package, including constraints and
foreign keys. Indexes are not compared.

The tool reports `PRAGMA integrity_check` and `PRAGMA foreign_key_check`.
Foreign-key violations from parties, vehicles, or injured/witness/passengers
to crashes are reported as expected crash-parent orphans. Violations in
derived relationships, including junction tables to their parents, fail
validation. Each category includes a total and at most 20 example violations.
No expected junction counts are inferred.

## Limits

The source hash and size identify the files supplied for this validation.
Database metadata stores only basenames, row counts, and converter version; it
does not store source hashes. Matching basenames and row counts therefore
cannot prove that the supplied files are the exact files used for the
historical conversion. Preserve provider acquisition details and the JSON
report with the release evidence.

Source reconciliation requires a complete set of loaded primary inputs.
Supplying a subset fails with an explicit partial-manifest report rather than
claiming full validation. DB-only mode remains available for database checks
when source data is unavailable.
