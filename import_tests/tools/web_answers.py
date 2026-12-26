"""Serve the web answers suite's requests from a schema, and keep the answers expected of them.

`serve` makes every request of `import_tests.tools.web_requests.REQUESTS` of the web
application in one ``opus_manage shell`` process (`import_tests.tools.web_session`) under a
run's configuration file, and returns each step's answer and the statements it sent.

The expected answers are one JSON file, `GOLDEN_FILE`, keyed by step name in the order the
steps are made. A step both brands answer alike has one answer there. A step whose
`import_tests.tools.web_requests.WebRequest.brands_differ` gives a reason has an object
holding each brand's own answer under the brand's name.

`record` folds one brand's answers into the file, which
`import_tests.tools.make_web_goldens` writes. The common answers are `REFERENCE_BRAND`'s:
recorded on that brand, they replace what the file held, and recorded on the other brand
they are compared with what the file holds and nothing is written if any differs, so a
common answer is never one brand's alone.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from import_tests.tools import build_run, fixture_layout
from import_tests.tools.web_requests import REQUESTS
from opus_config import DATABASE_BRANDS

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from import_tests.tools.web_requests import WebRequest

#: The expected answers.
GOLDEN_FILE = fixture_layout.GOLDENS_DIR / 'web_answers.json'

#: The brand whose run records the answers both brands must give.
REFERENCE_BRAND = 'MySQL'

#: How long the process making the requests may take, in seconds, before it is stopped.
#: It takes well under a minute; a step waiting on a lock nothing releases would otherwise
#: hold the job until the job's own limit.
SERVE_TIMEOUT_SECONDS = 600

#: What ``opus_manage shell -c`` runs: the checkout's root goes first on the path, since an
#: installed ``opus_manage`` does not have it there, and `web_session.serve` does the rest.
_SHELL_PROGRAM = """\
import sys
sys.path.insert(0, {root!r})
from import_tests.tools import web_session
web_session.serve({steps!r}, {answers!r})
"""


@dataclass(frozen=True)
class Served:
    """What the application answered to each step.

    Attributes:
        answers: Each step's answer, by the step's name, in the order the steps were made.
        statements: The statements each step sent, by the step's name, each with its
            parameters, as text.
    """

    answers: dict[str, Any]
    statements: dict[str, list[str]]


def serve(config_file: Path, work_dir: Path, requests: Sequence[WebRequest] = REQUESTS) -> Served:
    """Make every request of the web application serving a configuration's schema.

    Parameters:
        config_file: The configuration file, which names the schema and the brand.
        work_dir: A directory for the list of steps and the answers.
        requests: The steps, in order.

    Returns:
        The answers and the statements.

    Raises:
        RuntimeError: If the process making the requests exited with failure.
    """
    steps_file = work_dir / 'web_steps.json'
    answers_file = work_dir / 'web_answers.json'
    steps_file.write_text(json.dumps([request.as_step() for request in requests]), encoding='utf-8')
    opus_manage = shutil.which('opus_manage', path=str(build_run.THIS_PYTHON.parent))
    if opus_manage is None:
        raise RuntimeError(f'no opus_manage beside {build_run.THIS_PYTHON}')
    program = _SHELL_PROGRAM.format(
        root=str(fixture_layout.REPO_ROOT), steps=str(steps_file), answers=str(answers_file)
    )
    finished = subprocess.run(
        [opus_manage, 'shell', '-c', program],
        cwd=fixture_layout.REPO_ROOT,
        env=build_run.run_environment(config_file),
        capture_output=True,
        text=True,
        check=False,
        timeout=SERVE_TIMEOUT_SECONDS,
    )
    if finished.returncode != 0:
        raise RuntimeError(f'opus_manage shell exited {finished.returncode}: {finished.stderr}')
    results = json.loads(answers_file.read_text(encoding='utf-8'))
    return Served(
        answers={name: result['answer'] for name, result in results.items()},
        statements={name: result['statements'] for name, result in results.items()},
    )


def read_goldens() -> dict[str, Any]:
    """Return the expected answers, or nothing when none are recorded.

    Returns:
        The contents of `GOLDEN_FILE`, keyed by step name.
    """
    if not GOLDEN_FILE.is_file():
        return {}
    goldens: dict[str, Any] = json.loads(GOLDEN_FILE.read_text(encoding='utf-8'))
    return goldens


def write_goldens(goldens: dict[str, Any]) -> None:
    """Replace the expected answers.

    Parameters:
        goldens: The answers, keyed by step name, in the order they are written.
    """
    text = json.dumps(goldens, indent=1, ensure_ascii=False)
    GOLDEN_FILE.write_text(text + '\n', encoding='utf-8')


def expected_answer(goldens: dict[str, Any], request: WebRequest, brand: str) -> Any:
    """Return the answer a brand is expected to give to one step.

    Parameters:
        goldens: The expected answers (`read_goldens`).
        request: The step.
        brand: The brand.

    Returns:
        The step's one answer, or the brand's own when the brands differ; None when none
        is recorded.
    """
    recorded = goldens.get(request.name)
    if request.brands_differ is None or recorded is None:
        return recorded
    return recorded.get(brand)


def same_answer(first: Any, second: Any) -> bool:
    """Return whether two answers are the same JSON.

    Python finds ``True`` equal to ``1`` and ``1`` equal to ``1.0``, and JSON does not, so
    the answers are compared as the text they serialize to.

    Parameters:
        first: One answer, as read from JSON.
        second: The other.

    Returns:
        True when they serialize alike, whatever the order of an object's keys.
    """
    return json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def record(
    goldens: dict[str, Any], answers: dict[str, Any], brand: str
) -> tuple[dict[str, Any], list[str]]:
    """Fold one brand's answers into the expected answers.

    A step whose brands differ takes this brand's answer beside the other brand's. Any
    other step takes the answer on `REFERENCE_BRAND`, and on the other brand has it
    compared with the one recorded.

    Parameters:
        goldens: The expected answers so far.
        answers: The brand's answer to every step, by the step's name.
        brand: The brand that gave them.

    Returns:
        The expected answers, holding every step of `REQUESTS` and nothing else, in their
        order; and one line for each step whose common answer this brand does not give or
        that has none recorded, empty when the answers may be written.
    """
    folded: dict[str, Any] = {}
    problems = []
    for request in REQUESTS:
        answer = answers[request.name]
        recorded = goldens.get(request.name)
        if request.brands_differ is not None:
            # A step that had one answer until now has no brand's own yet.
            per_brand = {
                name: value
                for name, value in (recorded or {}).items()
                if name in DATABASE_BRANDS and name != brand
            }
            per_brand[brand] = answer
            folded[request.name] = dict(sorted(per_brand.items()))
        elif brand == REFERENCE_BRAND:
            folded[request.name] = answer
        elif recorded is None:
            problems.append(f'{request.name}: no {REFERENCE_BRAND} answer is recorded')
        elif not same_answer(recorded, answer):
            problems.append(f'{request.name}: {brand} does not give the recorded answer')
        else:
            folded[request.name] = recorded
    return folded, problems
