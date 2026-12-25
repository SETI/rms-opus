# Tools of the PostgreSQL port

Three tools were written while OPUS was made to run on PostgreSQL beside MySQL. Each did
its work and is kept here as a record, with its tests and the guide text that described
it. They are not part of the software: nothing runs, tests, lints, type-checks, builds
or ships this directory, and nothing outside it imports from it.

## What each tool was for

- **`brand_probe/`** (`benchmarks.brand_probe`), the cross-server probe. It ran the
  statements a `bench_db` capture recorded on MySQL against the MySQL reload of a copy
  and, translated, against its PostgreSQL copy, under the same rules on both servers,
  compared the rows each returned, and set the two servers' times side by side for the
  statements whose rows were equal. It timed the two servers before the web application
  could run on PostgreSQL. Its planner variants and each brand's cold-start limit were
  in `scenarios/brand_probe.toml`.
- **`pg_dialect/`** (`benchmarks.pg_dialect`), the translator the probe used. It turned
  one captured MySQL statement into the statement PostgreSQL was to run over the same
  rows, or named why it did not, guided by a copy's text profile.
- **`sql_capture/`** (`import_tests.tools.sql_capture`), a pytest plugin that recorded
  every statement a run of the import suite sent through MySQL's driver, and a comparer
  of two recordings. It showed that splitting the import's database layer by brand left
  the statements MySQL was sent as they were. It hooked the MySQL driver alone.

The application renders its own PostgreSQL statements, and the benchmark harness times
the application itself on both brands (`bench_import --brand postgresql`,
`bench_web --brand postgresql`), so neither the probe nor its translator measures the
product.

## Where everything is

- `brand_probe/`, `pg_dialect/`, `sql_capture/`: the three packages, whole.
- `scenarios/brand_probe.toml`: the probe's planner variants and cold-start limits.
- `tests/benchmarks/`: the tests of the probe and the translator. `conftest.py` and
  `test_restart_pool_guards.py` here hold only the parts of the files of those names in
  the live `tests/benchmarks/` whose subject was the probe; the rest of each stays
  there.
- `tests/import_tests/`: the tests of the capture tool.
- `guides/`: the sections the developer guides gave them, as they were.
  `dev_guide_benchmarks_probe.rst` is the cross-server probe's part of the benchmark
  guide's "Comparing MySQL with PostgreSQL", the translator, the sessions, the
  comparison of sessions and how to run one; the section on the copy stays in the
  benchmark guide. `dev_guide_testing_sql_capture.rst` is the testing guide's section on
  the capture tool. Neither is built.

## Running one

The code is as it last ran. It imports modules by the paths they had then
(`benchmarks.brand_probe`, `benchmarks.pg_dialect`, `import_tests.tools.sql_capture`,
`tests.benchmarks.conftest`), which no longer hold them, and it uses parts of the
harness that have changed since. To run a tool or its tests, check out commit
`e1541db0`, the last at which all three were in place, where they and their tests
passed:

```bash
git fetch origin pull/1603/head
git checkout e1541db0
```

The commit is in the history of pull request 1603 of `SETI/rms-opus`, which GitHub keeps
under that reference; `main` holds only the pull request's squashed result.

and follow the guide sections in `docs/` there.

## What the live tree kept

The harness still uses some of what these tools held, and kept it under names of its
own:

- The text profile a copy's load reads, `TextProfile` and `ColumnOrder`, is in
  `benchmarks/brand_copy/_text_profile.py`.
- The copy reads a view's `SELECT` with a tokenizer of its own
  (`view_tokens` in `benchmarks/brand_copy/_pg_layout.py`) in place of the translator's
  lexer.
- PostgreSQL identifiers are quoted by the import's
  `opus_import.importdb.pg_layout.names.quote_identifier`, which is the translator's
  quoter, character for character.
- The PostgreSQL cold-start limit the import and web benchmarks check is
  `COLD_START_LIMIT` in `benchmarks/web_postgresql.py`. The MySQL limit, which only the
  probe checked, is in `scenarios/brand_probe.toml` here.
