# Task runner for ccrs_to_sqlite. Quality checks are read-only and locked;
# deliberate dependency changes use `just lock` or `just deps-update`.

set shell := ["bash", "-euo", "pipefail", "-c"]

default:
    @just --list

lock:
    uv lock

sync:
    uv sync --locked --dev

deps-update PACKAGE="":
    #!/usr/bin/env bash
    if [[ -n "{{ PACKAGE }}" ]]; then
        uv lock --upgrade-package "{{ PACKAGE }}"
    else
        uv lock --upgrade
    fi

lint: lint-workflows
    uv run --locked ruff check .
    uv run --locked ruff format --check .

lint-workflows:
    #!/usr/bin/env bash
    if command -v actionlint >/dev/null 2>&1; then
        actionlint
    else
        echo "lint-workflows: actionlint is required; install it before linting workflows" >&2
        exit 1
    fi
    if command -v zizmor >/dev/null 2>&1; then
        zizmor --pedantic .github/workflows
    else
        echo "lint-workflows: zizmor is required; install it before linting workflows" >&2
        exit 1
    fi

format:
    uv run --locked ruff format .
    uv run --locked ruff check --fix .

type-check:
    uv run --locked mypy src/ccrs_to_sqlite/ tests/

test *args:
    uv run --locked pytest -vv {{ args }}

build:
    uv build --out-dir dist

package-check ARTIFACTS="":
    #!/usr/bin/env bash
    package_args=(--import ccrs_to_sqlite --distribution ccrs-to-sqlite --license LICENSE.md --typed --command ccrs_to_sqlite)
    if [[ -n "{{ ARTIFACTS }}" ]]; then
        package_args+=(--artifacts "{{ ARTIFACTS }}")
    fi
    bash scripts/package-check.sh "${package_args[@]}"

check: lint type-check test package-check

release *ARGS:
    bash scripts/release.sh {{ ARGS }}

# Rewrite the checked-in DDL snapshot after a deliberate schema change. The
# diff it produces is the review; nothing else in the suite catches a rename.
schema-snapshot:
    uv run python -c "import sys; sys.path.insert(0, 'tests'); \
      from test_schema import SCHEMA_SNAPSHOT, rendered_schema; \
      SCHEMA_SNAPSHOT.write_text(rendered_schema(), encoding='utf-8')"
    @echo "Wrote tests/data/schema.sql. Review the diff before committing."

# Rewrite the golden-test snapshot after a deliberate converter or schema change.
golden-snapshot:
    #!/usr/bin/env bash
    uv run python3 -c "
    import io, sqlite3, tempfile
    from contextlib import closing
    from pathlib import Path
    from ccrs_to_sqlite.main import SourceFiles, convert
    import sys; sys.path.insert(0, 'tests')
    from test_golden import _dump_data, GOLDEN_DIR, EXPECTED_SQL
    db = Path(tempfile.mktemp(suffix='.sqlite3'))
    sources = SourceFiles(
        crashes=(GOLDEN_DIR / 'crashes.csv',),
        parties=(GOLDEN_DIR / 'parties.csv',),
        injured=(GOLDEN_DIR / 'injuredwitnesspassengers.csv',),
    )
    convert(sources, db, progress=io.StringIO())
    with closing(sqlite3.connect(db)) as con:
        EXPECTED_SQL.write_text(_dump_data(con), encoding='utf-8')
    db.unlink()
    print(f'Wrote {EXPECTED_SQL}. Review the diff before committing.')
    "

# Remove build and cache artifacts
clean:
    rm -rf dist/ build/ *.egg-info .pytest_cache .ruff_cache .mypy_cache .venv

hooks-install:
    bash scripts/hooks-install.sh
