"""Programs behind the mini-holdings suite.

Three of them are run by hand and own what they write:
`import_tests.tools.make_mini_holdings` records the fixture from the real PDS holdings,
`import_tests.tools.make_mini_goldens` records the expected database contents from a
clean run, and `import_tests.tools.make_web_goldens` records the web application's answers
to `import_tests.tools.web_requests` from one. None of them runs in CI.

`import_tests.tools.sql_capture` records the SQL a run of the suite sends to MySQL and
compares two recordings; it is run by hand to show that a change left the statements as
they were.

The rest are shared: `import_tests.tools.build_run` is the only code that assembles the
temporary holdings tree and runs the pipeline, `import_tests.tools.golden_io` is the only
code that serializes a table, and `import_tests.tools.shelf_manifests` is the only code
that maps a manifest to the shelf file it stands for.
"""
