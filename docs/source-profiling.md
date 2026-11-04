# Source profiling

`scripts/profile_sources.py` produces a bounded report about CCRS CSV or gzip
files. It reuses the converter's source header checks, table converters,
vehicle extraction, make resolver, and colour resolver. It does not write a
database or change source data.

## Run a bounded profile

Provide one or more files and a new JSON output path:

```sh
uv run python scripts/profile_sources.py \
  --source tmp_data/crashes_2025.csv.gz \
  --source tmp_data/parties_2025.csv.gz \
  --output tmp_data/profile-2025.json
```

The default examines at most 1,000 logical CSV records in each file. Set
`--limit N` to choose another positive per-file limit. Use `--full` only when
an intentional scan to end of file is appropriate; it cannot be combined with
`--limit`. A bounded scan reports `complete: false` even if the file happens
to end at the limit, because it does not read beyond that boundary to verify
EOF.

The command refuses to overwrite an existing output and refuses an output path
that resolves to any named input. It accepts plain CSV and gzip sources via the
same opener as the converter. `--parse-error {strict,ignore,replace}` selects
the same undecodable-byte handling as the converter; the default is `strict`,
so a file that converts only under `ignore` or `replace` is reported as failed
unless the same mode is given here. A source with an unsupported or duplicate
header, an unreadable stream, or malformed CSV receives a failed status and a
bounded error excerpt; any evidence collected before a read failure remains in
that source report.

## Read the report

The top-level report records its UTC generation time, tool version, scan mode,
limits, status, and per-file results. Each source includes its resolved path,
basename, year label when present, file size and modification time, matched
source family, header result, number of logical records examined, row-width
anomalies, and whether EOF was reached. It does not hash the file. A bounded
prefix scan does not establish the identity or completeness of the whole
source.

`record_counts` separates table conversion successes and failures, missing
primary keys, and vehicle conversion failures. A table conversion success does
not prove that a row would load: this report does not detect duplicate keys or
all database constraints. Ragged rows count toward the record limit and are
reported as width anomalies without being counted as converter failures.

Raw evidence (`categorical_values`, `leading_zero_lexemes`, `stated_age_counts`,
and each group's `populated_raw_group_count`) covers every logical record that
passes the width check, including rows the loader later skips. Converted
evidence (`eligible_raw_group_count`, `vehicle_rows_converted_count`, and the
make and colour metrics) covers only rows that convert and have a primary key.

`paired_conversion_counts` reports, for each paired crash time column, how
many table-converted rows resolved a non-null value and how many resolved to
null.

`leading_zero_lexemes` reports counts and capped examples for mapped INTEGER
fields, including vehicle type IDs and years. TEXT codes such as city codes
are not treated as integer candidates. The profiler observes source spellings;
it does not change the schema or converter behavior.

`stated_age_counts` counts raw `StatedAge` cells on parties and injured,
witness and passenger rows: exactly `0` (the not-stated value) and blank.
Other spellings, such as `00`, appear only in `leading_zero_lexemes`.

`categorical_values` records up to 200 distinct values per field or pair in
first-seen order. Values are stored as source cells without trimming, so an
empty cell and a whitespace-only cell are separate keys, and literal text such
as `<blank>` stays distinct from both. Values longer than 120 characters are
counted separately with at most 10 excerpts. `overflow_record_count` counts
records whose value was not retained because the cap was full, not distinct
values. The report sets `truncated` when either limit applies. The 200 cap
covers two-digit vehicle type IDs with room for description variants; free-text
fields such as city names are expected to truncate. These counts are bounded
evidence, not a ranking of the most frequent values or a complete domain
listing.

`make_colour_coverage` reports two populations. `populated_raw_group_count`
counts vehicle groups with any content on rows that pass the width check.
`eligible_raw_group_count` counts the populated groups on rows that convert and
have a primary key; the make and colour metrics cover only those groups, so
`make.raw_blank_count + make.raw_nonempty_count` equals the eligible count.
Make metrics separate blank, mapped, and nonempty unmapped raw makes. Colour
metrics report whether normalization produced any output; that does not mean
every raw colour segment was resolved. `vehicle_rows_converted_count` counts
converted vehicle rows. Vehicle-only conversion failures do not remove a
successfully converted party from the party table conversion count.

The report documents source and converter evidence only. It does not establish
historical snapshot identity, source completeness, semantic parity with
SWITRS, analytical classifications, or release acceptance. The JSON counters
can guide those later checks but do not replace them.

## Verification and limits

Reviewed on 2026-11-03. Synthetic tests cover header matching, width and
conversion anomalies, bounded and full modes, capped categories, decoding
modes, truncated gzip, and the output guards. `just check` passes with 539
tests and 99.27% coverage.

Real-source smoke checks, not validation:

- A 100-record bounded profile of every local file (2016–2026 in
  `../ccrs-data`, and 2025 in `tmp_data/`) found no header, width, conversion,
  or primary-key failures.
- A 5,000-record profile of the 2025 files hit the category cap. Vehicle type
  1 retained 48 values, which the former cap of 40 would have truncated.
- A truncated gzip copy of `parties_2025` failed with `read_or_validation_error`
  and kept 3,460 records as partial evidence. A non-CSV input failed at the
  header.

Remaining limits:

- A bounded profile is a prefix. It reports `complete: false`, even at EOF.
- `../ccrs-data` and `tmp_data/` both hold 2025 files, but their sizes differ.
  Which snapshot each set came from is unresolved. This is a snapshot-identity
  question for V01.
- Raw evidence covers every record that passes the width check. Converted
  evidence covers only rows that convert and have a primary key.
- City-name and city-code fields were truncated in the 5,000-record 2025
  profile. Truncation is reported; the retained values are not a complete
  domain listing.
