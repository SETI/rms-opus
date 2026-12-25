# Working in rms-opus

Orientation for an AI coding assistant working in this repository. The developer
documentation is the authority on everything below; this file exists so a fresh
context knows where to look.

## What this is

rms-opus is OPUS, the search tool for the PDS Ring-Moon Systems Node. It is one
pip-installable distribution containing an import pipeline that populates a database
from PDS3/PDS4 holdings, and a Django web application serving the public OPUS API and
UI. Both run on MySQL or on PostgreSQL, whichever `[database] brand` names.

## Layout and entry points

Everything importable lives under `src/`: `opus_config` (the TOML configuration
loader), `opus_support` (unit, time, clock, angle and orbit conversions),
`opus_import` (the import pipeline), `opus_log_analyzer` (the server log analyzer)
and `opus_app` (the Django project), plus `opus_deploy` (the server deploy chain, which
is shell shipped as package data). Three installed commands are OPUS programs, each with
an equivalent module form: `opus_import` (`python -m opus_import`), `opus_log_analyzer`
(`python -m opus_log_analyzer`) and `opus_error_analyzer`
(`python -m opus_log_analyzer.error_analyzer`, a module rather than a package because a
package has one `__main__`). Four more exist so that an installation with no checkout can
do everything a server needs, and have no module form: `opus_manage` is Django's own
management command line with the settings module already named, so only `OPUS_CONFIG` is
needed in the environment; `opus_config_template` writes `opus.toml.template` (which
ships inside `opus_config`) into the working directory; `opus_import_all` runs the
full-holdings import sequence; and `opus_deploy_scripts` writes out the deploy chain.

`docs/dev_guide_layout.rst` annotates the whole tree. Build the documentation with
`scripts/read-docs.sh`, or read it at <https://rms-opus.readthedocs.io>.

## Configuration

Every process reads one TOML file, located by the `OPUS_CONFIG` environment
variable. The loader has no default path: an unset or empty variable is an error
naming the variable. The `opus_config_template` command writes out
`opus.toml.template`, the file to copy and fill in;
`tests/fixtures/opus_ci.toml` is the dummy configuration the holdings-free jobs
run against, and the one `docs/conf.py` falls back to so a documentation build
works without the variable set.

## Tests

Three suites, selected by path:

- `pytest` — the holdings-free unit suite (`tests/`), the default run.
- `pytest import_tests` — the import pipeline end to end against the checked-in
  mini-holdings fixture. Needs a reachable MySQL or PostgreSQL server; no PDS
  holdings.
- `pytest integration_tests` — the golden-response API suite against a populated
  database. Needs the terabyte holdings and a full import behind it, so it runs on
  the Ring-Moon Systems Node's own hardware rather than anywhere else.

`docs/dev_guide_testing.rst` says what each suite needs and how to run it.

Performance is measured by the benchmark harness in `benchmarks/`, which is not a test
suite: it runs import, database and web measurements against servers it starts
itself, and writes result files to a directory outside the repository, named by
`[results] root` in `benchmarks/scenarios/server.toml`.
`docs/dev_guide_benchmarks.rst` is its guide.

`scripts/run-all-checks.sh` runs the gates rather than a suite — ruff, mypy,
pytest, pyroma, bandit, vulture, pip-audit, Sphinx, codespell and PyMarkdown. Run it before proposing a change; `--import-tests` adds the
import suite, which it otherwise leaves out because that one needs a database.

## Standards

The coding and documentation standards live in `.claude/`. The rules in
`.claude/rules/*.md` apply to every session: Python style, testing, the
documentation foundation, dependencies, environment and CI, security, logging in
the import pipeline, and the JavaScript front end. The task-specific standards are
skills in `.claude/skills/<name>/SKILL.md`, loaded when the task calls for them:
the README, user guide, developer guide and how-to articles; commits and
branches, pull requests and bug reports; the documentation, test-suite and
codebase critiques; and running the checks. Follow them. One
repository-specific waiver: the public web API's behavior is preserved even where
those standards forbid backwards compatibility, because external callers depend
on it — see `docs/dev_guide_conventions.rst`. That waiver covers the public API
only; internal code carries no compatibility shims.

Two rules worth stating here because they are easy to violate while being helpful:
a comment or docstring describes the code as it is now, never how it came to be;
and a claim about the code that can be counted is either measured or not made —
state the command that regenerates a set rather than writing the set out.

## History

`plans/archive/` and `critiques/archive/` hold the design documents behind the
current tree and the reviews of them. They are a record of decisions already
taken, not a specification of work to do, and nothing in them describes the
software more accurately than the software and its documentation do.

`archive/` holds code kept the same way: tools that did their work, with their tests
and guide text, as they last ran. Nothing runs, checks or ships it, and nothing live
imports it; its `README.md` names the commit at which each tool last ran in place.
