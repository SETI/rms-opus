---
name: bug-report
description: Standards for writing clear, reproducible bug reports with severity, evidence, and environment details. Use when writing, filing, or reviewing a bug report or GitHub issue.
---

# Bug Report Standards

## 1. Core Components

Every bug report MUST include:

- **Clear title** — Describes the symptom and its location (e.g., "`Profile.from_file` raises KeyError on valid FITS header").
- **Reproduction steps** — Numbered, minimal steps (ideally a short script) anyone can follow.
- **Expected vs. actual behavior** — Side-by-side comparison.
- **Environment** — Python version, OS, package version, relevant dependency versions.
- **Severity** — Assessed per the scale below.
- **Evidence** — Tracebacks, log output, or screenshots of incorrect results.

## 2. Severity Scale

| Level | Criteria |
|-------|----------|
| **Critical** | Crash, data corruption, silent wrong results, or security vulnerability. |
| **High** | Major feature broken or blocking for many users. |
| **Medium** | Non-critical feature broken or produces degraded results. |
| **Low** | Minor issue, documentation error, or cosmetic problem. |
| **Trivial** | Very minor issue with negligible user impact. |

## 3. Report Template

```markdown
# Bug Report: [Concise title]

## Description
[1-2 sentences: what is broken and its impact.]

## Environment
- **Python version**: [e.g., 3.12.4]
- **OS**: [e.g., Ubuntu 24.04, macOS 14.5, Windows 11]
- **Package version**: [e.g., rms-opus 3.24.0]
- **Key dependency versions**: [e.g., django 5.2.4, rms-pdsfile 1.0.2]
- **Installation method**: [e.g., pip install rms-opus, editable install]

## Severity
[Level] — [Brief justification]

## Steps to Reproduce
1. Install: `pip install rms-opus==<version>`
2. Run:
   (Example)
3. Observe the error.

## Expected Behavior
[What should happen.]

## Actual Behavior
[What actually happens, including the full traceback.]

## Traceback / Logs / Screenshots / Other Evidence
[Paste full traceback, relevant log output, screenshots, or other relevant evidence
here when available]

## Additional Notes
[Workarounds, frequency, related issues.]

## Possible Fix
[Optional: suspected root cause or fix direction.]
```

## 4. Writing Guidelines

1. Be objective and factual — no blame or subjective language.
2. One issue per report.
3. Include exact version numbers and full tracebacks.
4. Keep reproduction steps as short as possible while remaining unambiguous.
5. Verify the bug is reproducible before submitting.

## 5. Adaptation

Adjust the template for the project's GitHub Issues and add project-specific fields (e.g., affected data set, mission, instrument).
