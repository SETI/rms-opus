---
description: Logging in the import pipeline (opus_import) with PdsLogger (rms-pdslogger) — the ImportLog wrapper, sections, deferred formatting, and the stage-handler pattern.
paths:
  - "src/opus_import/**"
---

# Logging Best Practices

## 1. Scope

The import pipeline, `src/opus_import/`, logs through `pdslogger.PdsLogger` (the
`rms-pdslogger` package), and this rule governs that package. The other packages
log differently and are outside it: the Django application (`src/opus_app/`) uses
the standard `logging` module configured by Django's `LOGGING` setting in
`opus_app/settings.py`, and the log analyzer writes its reports itself.

Inside `opus_import`:

- Emit messages through PdsLogger, never through the standard `logging`
  module. The legitimate uses of `import logging` are its level constants
  (`logging.INFO`, `logging.DEBUG`) passed to `pdslogger` handler factories, and
  type annotations for the standard handler objects those factories return.
- NEVER call bare `print()` for diagnostics. The one place that writes to the
  terminal directly is the `opus_import_all` coordinator's progress display
  (`coordinator.py`, `import_all.py`), which is a user interface, not a log.
- `opus_import.cli` builds an import run's logger and its handlers (the info and
  debug log files, stdout, and the warning and error logs), and the
  `opus_import_all` coordinator builds its own for the runs it starts. Other code
  logs to the logger it is handed rather than creating one.

## 2. Logging from Pipeline Code: `ctx.log`

Pipeline code (the steps, the obs classes, and the helpers they call) logs
through `ctx.log`, the `ImportLog` bound to the run's `ImportContext`, rather
than through `ctx.logger` directly:

- `ImportLog` prefixes every message with the bundle, index row and primary
  filespec the context is on, so a message read out of a log file names the
  observation that produced it.
- `ctx.log.error()` also marks the import as having produced bad data, which is
  what aborts the run unless `--ignore-errors` was given. Logging an error any
  other way loses that.
- `ctx.log.nonrepeating_error()` and `ctx.log.nonrepeating_warning()` log a given
  message once per run. Use them for a fault that every row of an index would
  otherwise repeat.
- In a pool worker the context is capturing (see `opus_import/deferred.py`): a
  worker must not write to the import's log files, so `ImportLog` records each
  call for the import's own process to replay in order. A direct `ctx.logger`
  call from a worker bypasses that record.

`ctx.logger` itself is for the `open()`/`close()` section calls and for handing
the logger to code outside the pipeline.

## 3. Structuring Output with `logger.open()`

Use `with logger.open(header)` (or a matching `open()`/`close()` pair) to group
related log lines under a named section header. This creates a visual block in
both the console and the log files, and is the expected way to delimit a logical
unit of work, such as one bundle.

```python
# GOOD - wrap a logical unit of work in a named section
with logger.open(f'IMPORT BUNDLE: {bundle_id}'):
    import_bundle()

# GOOD - optional level= to control visibility
with logger.open('EXPENSIVE STEP', level=log_level):
    ...
```

- Sections may be nested; indentation in the output reflects the nesting.
- f-strings ARE acceptable in the header argument, because the header is always
  rendered.

## 4. Logging Calls

In new logging calls, prefer `%`-style arguments to an f-string, so that the
interpolation is deferred until the message is emitted at an enabled level.
`ImportLog`'s `debug()`, `info()`, `warning()` and `error()`, and
`PdsLogger.log()`, take the arguments after the message. `nonrepeating_error()`
and `nonrepeating_warning()` take only the message, because the finished text is
what they compare to decide whether it has been logged before, so format it
first:

```python
# GOOD - arguments interpolated only if the level is enabled
ctx.log.warning('Unknown target name %r', target_name)
logger.log('info', 'Writing metadata to %s', metadata_file)

# nonrepeating_*() take one finished message
ctx.log.nonrepeating_warning(f'Unknown instrument host {host!r}')

# AVOID in a debug-level call on a hot path - the f-string is always evaluated
ctx.log.debug(f'Row values: {row}')
```

- `ImportLog` has the levels `debug`, `info`, `warning` and `error`, plus the
  `nonrepeating_*` pair. It has no `exception()` or `fatal()`.
- An `except` block that ends the handling there records the traceback in the
  error message itself, unless the run was started with
  `--log-suppress-traceback`, and logs it through `import_util.log_error()`:

  ```python
  except Exception:
      msg = f'Exception during reading of "{filename}"'
      if not ctx.args.log_suppress_traceback:
          msg += ':\n' + traceback.format_exc()
      import_util.log_error(ctx, msg)
  ```

- A stage that catches an exception only to add context and re-raise it logs the
  context with `ctx.log.error()`, without the traceback, and then `raise`s; the
  handler that finally ends the handling records the traceback once.

## 5. Quick Reference

| Task | Pattern |
|------|---------|
| Log from pipeline code | `ctx.log.warning('msg')` / `ctx.log.error('msg')` |
| A fault every row would repeat | `ctx.log.nonrepeating_warning('msg')` |
| Deferred formatting | `ctx.log.info('value=%s', value)` |
| Named section | `with logger.open('SECTION HEADER'):` |
| Named section + level | `with logger.open('HEADER', level='DEBUG'):` |
| Exception in except block | message plus `traceback.format_exc()` (unless `ctx.args.log_suppress_traceback`), then `import_util.log_error(ctx, msg)` |
| Stage handler that re-raises | `ctx.log.error('msg: %s', exc)` then `raise`; the handler that ends the handling records the traceback once |
| Standard-library logging | Only level constants and handler type annotations |
