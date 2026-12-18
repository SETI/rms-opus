"""Capture the SQL a run of the import suite sends to MySQL, and compare two captures.

The import pipeline's database layer may be rewritten without its MySQL statements
changing. A capture is the proof: `import_tests.tools.sql_capture.plugin` records every
statement of a run of ``pytest import_tests``, grouped by test;
`import_tests.tools.sql_capture.compare` reads two captures back, removes what legitimately
differs between two runs of the same code, and names the test and the statement of every
difference that remains.

`import_tests.tools.sql_capture.hook` is the recording itself, and
``startup/sitecustomize.py`` is what starts it in the processes the suite spawns.
"""
