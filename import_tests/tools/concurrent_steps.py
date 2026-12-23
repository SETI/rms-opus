"""Several ``opus_import`` invocations run at once, each draining its pipes as it runs.

An invocation that fills a pipe nobody reads blocks, holding whatever it holds -- a
claimed bundle, or a lock another of the invocations waits for -- so the processes'
pipes are drained together (`communicate_all`) while they run (`run_concurrently`).
"""

from __future__ import annotations

import subprocess  # nosec B404 - this interpreter and the pipeline's own module
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from import_tests.tools import fixture_layout
from import_tests.tools.build_run import THIS_PYTHON, StepResult, run_environment

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path


def communicate_all(processes: Sequence[subprocess.Popen[str]]) -> list[tuple[str, str]]:
    """Wait for every process to exit, draining all of their pipes at once.

    Draining one process's pipes at a time would leave the others' undrained, and a
    process that fills a pipe then blocks, holding whatever it holds -- a claimed bundle,
    or a lock another of the processes waits for -- until its turn comes.

    Parameters:
        processes: Processes started with their standard output and error piped, as text.

    Returns:
        Each process's standard output and error, in the order of `processes`.
    """
    if len(processes) == 0:
        return []
    with ThreadPoolExecutor(max_workers=len(processes)) as executor:
        return list(executor.map(lambda process: process.communicate(), processes))


def run_concurrently(
    config_files: Sequence[Path],
    arguments: Sequence[str],
    *,
    extra_environment: Mapping[str, str] | None = None,
    while_running: Callable[[], None] | None = None,
) -> list[StepResult]:
    """Start one ``opus_import`` invocation per configuration at once, and wait for all.

    Parameters:
        config_files: Each process's configuration, which names its own log directory.
        arguments: The command line every process runs, after ``python -m opus_import``.
        extra_environment: Variables added to every process's environment, or None.
        while_running: Called once the processes have started, while their pipes are
            drained, or None. If it raises, every process is killed and the exception
            propagates.

    Returns:
        What each invocation did, in the order of `config_files`.

    Raises:
        OSError: A process could not be started; the ones already started are killed
            and reaped first.
    """
    processes: list[subprocess.Popen[str]] = []
    try:
        for config_file in config_files:
            environment = {**run_environment(config_file), **(extra_environment or {})}
            processes.append(
                subprocess.Popen(  # nosec B603 - this interpreter and the pipeline's own module
                    [str(THIS_PYTHON), '-m', 'opus_import', *arguments],
                    cwd=fixture_layout.REPO_ROOT,
                    env=environment,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
    except BaseException:
        for process in processes:
            process.kill()
            process.communicate()
        raise
    with ThreadPoolExecutor(max_workers=1) as executor:
        drained = executor.submit(communicate_all, processes)
        try:
            if while_running is not None:
                while_running()
        except BaseException:
            for process in processes:
                process.kill()
            raise
        outputs = drained.result()
    return [
        StepResult(
            arguments=tuple(arguments),
            returncode=process.returncode,
            stdout=stdout,
            stderr=stderr,
        )
        for process, (stdout, stderr) in zip(processes, outputs, strict=True)
    ]
