---
name: pull-request
description: PR structure, purpose, implementation details, testing evidence, and review checklist. Use when writing a pull request title or description, or when reviewing a pull request.
---

# Pull Request Standards

## Scope of review

Treat the PR as a **single unit of change**. The diff to review is the set of all commits on the current branch back to its **immediate root** (the merge-base with the target branch). Consider the net result of those commits together; do **not** comment on differences that exist only between commits within the PR (e.g. "you fixed X in a later commit" or "commit 2 undid part of commit 1"). Review the final state of the branch against the base.

## Formatting

**Never hard-wrap prose written for GitHub.** This governs **PR titles, PR descriptions, and review comments** — everything typed into a GitHub text box rather than committed as a file. Write each paragraph as one long line and let GitHub reflow it.

The reason is that GitHub renders these as Markdown in a column whose width depends on the reader's window, so hard-wrapped text is re-wrapped a second time and arrives ragged — and the newlines survive into every quoted reply, every email notification, and every diff of an edited description. A line break inserted for a 72-column terminal is a formatting decision imposed on readers who are not using one.

Code blocks, tables and quoted output are exempt: their line breaks are content, not presentation.

## Principles

1. **Descriptive title** — Summarize the change in an imperative sentence (e.g., "Add caching to profile lookup").
2. **Purpose first** — Explain *why* the change is needed before *how* it was done.
3. **Scope** — One logical change per PR. Split unrelated changes into separate PRs.
4. **Testing evidence** — Document automated and manual testing performed.
5. **Impact assessment** — Note potential effects on the public API, performance, or dependent packages (Potential Impacts section).
6. **Linked issues** — Reference related GitHub issues using `Closes #NNN` syntax. Each issue must be listed separately like `Closes #NNN. Closes #MMM.`.

## Template

The PR template is in `.github/pull_request_template.md` and is applied automatically when a new PR is opened. Fill out every section:

- **Purpose** — Why the change is needed; link issue with `Closes #NNN. Closes #MMM.`.
- **Changes / Implementation Details** — What changed and how it was implemented; technical approaches chosen and non-obvious design decisions.
- **Testing** — Describe tests changed and new tests added along with test results.
- **Potential Impacts** — Public API, backward compatibility, performance, downstream; write "None" if straightforward.
- **Notes** — Optional; delete only if not needed (tricky areas, follow-up work).

## Guidance

- **Library-specific** — Call out public API changes, deprecations, and migration notes in Potential Impacts.
- **Required reviewers** — Tag maintainers for changes to core modules.
- **Brevity vs. completeness** — Short enough that authors fill everything out; detailed enough for a reviewer with no other context. If understanding the context for the change requires substantial knowledge, include a discussion of the motivation for the change and its details that is suitable for a reviewer with limited knowledge of the codebase and the concepts being discussed.
