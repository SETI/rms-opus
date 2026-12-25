"""Record the web application's answers to the web answers suite's requests.

Run on a machine with a MySQL or PostgreSQL server; no holdings are needed. It imports
the mini-holdings fixture as `import_tests.tools.make_mini_goldens` does, refuses to go on
unless that run was clean, makes every request of `import_tests.tools.web_requests` of the
web application serving the run's schema, and folds the answers into
``import_tests/goldens/web_answers.json`` (`import_tests.tools.web_answers.record`)::

    python -m import_tests.tools.make_web_goldens

The server, its brand and the database a PostgreSQL connection opens are wherever
`import_tests.tools.db_credentials` says the suite would look. Run it on MySQL first, which
records the answers both brands must give and MySQL's own where the brands differ, and then
on PostgreSQL, which records PostgreSQL's own and writes nothing if any of its other
answers differs from the one MySQL gave. Review the file's difference after each run.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from import_tests.tools import build_run, fixture_layout, web_answers
from import_tests.tools.db_credentials import resolve_credentials
from import_tests.tools.make_mini_goldens import check_run_is_clean


def main() -> int:
    """Import the fixture, serve the requests from it, and record the answers if allowed.

    Returns:
        0 when the answers were written, 1 when the run was not clean or the answers may
        not be written.
    """
    credentials = resolve_credentials()
    schema = fixture_layout.schema_name(os.getpid())
    with tempfile.TemporaryDirectory(prefix='web_answers_goldens_') as temporary:
        root = Path(temporary)
        goldens: dict[str, Any] = {}
        try:
            run = build_run.perform_run(root / 'run', schema, credentials)
            problems = check_run_is_clean(run, credentials)
            if len(problems) == 0:
                served = web_answers.serve(run.paths.config_file, root)
                goldens, problems = web_answers.record(
                    web_answers.read_goldens(), served.answers, credentials.brand
                )
        finally:
            build_run.drop_schema(credentials, schema)
    if len(problems) > 0:
        print('Refusing to write the web answers:')
        for problem in problems:
            print(f'  {problem}')
        return 1
    web_answers.write_goldens(goldens)
    print(f'Wrote {credentials.brand} answers to {len(goldens)} requests')
    return 0


if __name__ == '__main__':
    sys.exit(main())
