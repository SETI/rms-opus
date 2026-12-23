---
name: run-all-checks
description: Run all linting, type checking, tests, security and dead-code scans, spelling and Markdown lint, and the documentation build for the project. Check for errors and warnings, then fix any problems found. Use when the user asks to run checks, verify the build, run CI locally, or fix lint/type/test errors.
---

# Run All Checks

Execute all project checks and fix any errors found. This skill follows
`scripts/run-all-checks.sh` and this repository's layout: the packages under
`src/`, the holdings-free unit suite in `tests/`, the import suite in
`import_tests/`, the live-database suite in `integration_tests/`, the benchmark
harness in `benchmarks/`, and the documentation in `docs/`.

## The script controls which checks are enabled

`scripts/run-all-checks.sh` is the **single source of truth** for which checks this repository runs. The set of checks MUST be consistent across this skill (the AI), the CI/CD pipeline (`.github/workflows/run-tests.yml`), and the script — and the script is authoritative.

- Run the checks the script actually runs, and **only** those. A check whose `ENABLE_*` default is false in the script is not part of the gate; skip it rather than running it anyway.
- When the script and this skill disagree, follow the script, and bring this skill back into step with it.
- If you believe a check should be added or removed, change it in `scripts/run-all-checks.sh` first (and keep CI/CD in step with it), rather than running an out-of-band check from the skill.

## Quick Start

1. Run all checks with the script.
2. Review output for errors and warnings.
3. Fix any issues found.
4. Re-run checks to verify fixes.

## Using the Script

From the project root, with the development environment installed
(`pip install -e ".[dev,benchmarks]"` in a virtual environment):

```bash
./scripts/run-all-checks.sh
```

The script activates the virtual environment at `./venv`, or the one `VENV` (or
`VENV_PATH`) names. Everything that reads OPUS settings needs `OPUS_CONFIG`, and
the script sets it to the checked-in dummy configuration,
`tests/fixtures/opus_ci.toml`, unless you exported one.

Options:

- **Default**: run every enabled check, in parallel lanes (code, Sphinx, text).
- `-c, --code`: only the code checks (ruff check, ruff format, mypy, pytest, pyroma, bandit, vulture, and pip-audit when enabled).
- `-d, --docs`: only the Sphinx build and the text checks (codespell, PyMarkdown).
- `-m, --markdown`: only the text checks; `--codespell` or `--pymarkdown` for one of them.
- `--ruff-check`, `--ruff-format`, `--mypy`, `--pytest`, `--pyroma`, `--bandit`, `--vulture`, `--pip-audit`, `--sphinx`: one check each; they combine.
- `--import-tests`: also run the import suite, which needs a reachable MySQL or PostgreSQL server: the `OPUS_TEST_DB_*` variables name it, or, with none of them set, the `OPUS_CONFIG` file. It is never part of a default run; on its own it is added to the full run, and with another selection flag it is added to that selection.
- `-w, --pytest-workers N`: pytest workers (`auto`, `1`, or a number).
- `-s, --sequential` / `-p, --parallel`: run the lanes one after another (easier to read) or together (the default).
- `-h, --help`: show usage.

Each check runs only when it is both selected and enabled; an `ENABLE_*`
variable exported for one run overrides the default the script sets.

## What Each Check Runs

The path lists are variables at the top of the script (`OPUS_RUFF_PATHS`,
`OPUS_MYPY_PATHS`, `OPUS_BANDIT_PATHS`, `OPUS_VULTURE_PATHS`,
`OPUS_CODESPELL_PATHS`), and the CI lint job carries the same lists. Read them
there rather than from this skill. Each tool's settings are in `pyproject.toml`.

| Check | Command (from the script) | Configured by |
|-------|---------------------------|---------------|
| Ruff | `ruff check $OPUS_RUFF_PATHS`, `ruff format --check $OPUS_RUFF_PATHS` | `[tool.ruff]` |
| mypy | `mypy $OPUS_MYPY_PATHS` (strict, with the django-stubs plugin) | `[tool.mypy]`, `[tool.django-stubs]` |
| pytest | `pytest -n auto --dist loadscope tests` | `[tool.pytest.ini_options]` |
| import suite | `pytest import_tests` (opt-in, `--import-tests`) | `import_tests/conftest.py` |
| pyroma | `pyroma .` | `[project]` metadata |
| bandit | `bandit -c pyproject.toml -r $OPUS_BANDIT_PATHS` | `[tool.bandit]` |
| vulture | `vulture $OPUS_VULTURE_PATHS` | `[tool.vulture]`, `vulture_whitelist.py` |
| pip-audit | `pip-audit --skip-editable`, with `--ignore-vuln` for each ID in `$OPUS_PIP_AUDIT_IGNORES` | the installed environment; the accepted advisories and their reasons are beside `OPUS_PIP_AUDIT_IGNORES` in the script |
| Sphinx | `make html SPHINXOPTS="-W -n"` in `docs/` | `docs/conf.py` |
| codespell | `codespell $OPUS_CODESPELL_PATHS` | `[tool.codespell]`, `.codespell-dictionary.txt` |
| PyMarkdown | `pymarkdown scan` over the Markdown files, and `pymarkdown scan -r .claude` | `[tool.pymarkdown]` |

The unit run measures no coverage. The coverage floor, `fail_under` in
`[tool.coverage.report]`, belongs to the Import Coverage CI job, which combines what
`pytest import_tests --cov` reaches on MySQL and on PostgreSQL; see
`docs/dev_guide_testing.rst`.

## Execution Workflow

```text
Check Progress:
- [ ] Ruff check and ruff format --check
- [ ] mypy
- [ ] pytest (tests/)
- [ ] pyroma
- [ ] bandit
- [ ] vulture
- [ ] pip-audit (when enabled)
- [ ] codespell
- [ ] PyMarkdown
- [ ] Sphinx build with -W -n
- [ ] Import suite, when the change touches the import pipeline and a MySQL or PostgreSQL server is available
- [ ] All errors fixed
- [ ] Re-verify all checks pass
```

### Step 1: Run Checks

Use the script. Fix any non-zero exit codes.

### Step 2: Analyze Results

- **Errors**: Must be fixed (non-zero exit).
- **Warnings**: Sphinx is run with `-W -n`, so docs warnings, including unresolved cross-references, fail the check; fix them so the build passes. pytest turns every warning into an error (`filterwarnings = ["error"]`).

Common error types:

| Check   | Error pattern              | Typical fix                    |
|---------|----------------------------|--------------------------------|
| ruff    | `F401` unused import       | Remove import                  |
| ruff format | `Would reformat: <file>` | Run `ruff format` on the file |
| mypy    | `error: Name "X" not defined` | Add import or fix typo      |
| pytest  | `FAILED` / `ERROR`        | Fix test or code under test   |
| bandit  | `Issue: [Bxxx:...]`       | Fix the code, or mark that statement `# nosec Bxxx - <reason>` |
| vulture | `unused function 'x'`     | Delete the dead code; add to `vulture_whitelist.py` only when vulture cannot see the use |
| pymarkdown | Rule ID + message       | Fix Markdown style/structure   |
| codespell | `word ==> correction`   | Fix the spelling. If the word is correct here, mark that line `codespell:ignore <word>`, or, for a term used across the tree, add it to `ignore-words-list` in `pyproject.toml` with a comment saying why |
| sphinx  | `reference target not found` | Fix the reference, or add the package to `intersphinx_mapping` |
| pip-audit | Package, version, and vulnerability ID | Raise the minimum version in `pyproject.toml`. If no fixed release exists and the vulnerable path cannot be reached with outside input, the maintainer may accept it: add the ID to `OPUS_PIP_AUDIT_IGNORES` in the script and `PIP_AUDIT_IGNORES` in the CI lint job, with the reason |
| pip-audit | Vulnerability in `pip` or `setuptools` | Upgrade them in the virtual environment (`pip install --upgrade pip setuptools`) |

### Step 3: Fix Issues

For each error: read the message, open the file and line, apply the fix. Re-run the failing check to confirm. The suppression rules are strict here: ruff's per-file-ignores table is empty, mypy silences no module, and each `# noqa`, `# type: ignore[...]` or `# nosec` names its code and carries its reason (see `docs/dev_guide_conventions.rst`).

### Step 4: Re-verify

Run the full script again; all checks should pass (exit code 0).

## Success Criteria

All checks pass when the script ends with `✓ SUCCESS`:

- `ruff check` → All checks passed
- `ruff format --check` → files already formatted
- `mypy` → Success: no issues found
- `pytest` → All tests pass
- `pyroma` → exits 0
- `bandit` → no issues
- `vulture` → no output
- `pip-audit` → No known vulnerabilities found (when enabled)
- `codespell` → No misspellings reported
- `pymarkdown scan` → No violations
- `make html SPHINXOPTS="-W -n"` (in docs/) → Build completes with exit 0
