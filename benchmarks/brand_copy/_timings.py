"""The per-table, per-phase timings of a load, and the metrics they become."""

from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

#: The prefix of every metric a load records.
METRIC_PREFIX = 'brand_load'

#: The phases of a load, in the order they run. Each statement timed belongs to one.
PHASES = (
    'create',
    'rows',
    'indexes',
    'upper_indexes',
    'foreign_keys',
    'foreign_key_validation',
    'views',
    'sequences',
    'settle',
)


@dataclass
class LoadTimings:
    """The client wall time of each statement of a load, by table and phase.

    Attributes:
        tables: For each table (or view), each step's seconds. A step is a phase's name,
            or ``index.<key>`` and ``upper_index.<key>`` for one index build.
        table_phases: For each table (or view), each phase's seconds over its steps.
        phases: Each phase's seconds over every table, for the phases that ran.
        index_settings: For each index-building statement, what the session gave it.
    """

    tables: dict[str, dict[str, float]] = field(default_factory=dict)
    table_phases: dict[str, dict[str, float]] = field(default_factory=dict)
    phases: dict[str, float] = field(default_factory=dict)
    index_settings: dict[str, dict[str, Any]] = field(default_factory=dict)

    @contextlib.contextmanager
    def timed(self, table: str, phase: str, step: str | None = None) -> Iterator[None]:
        """Time a block as one step of a table's phase.

        Parameters:
            table: The table or view.
            phase: One of `PHASES`.
            step: The step's name when it is not the phase's own, such as an index's.

        Yields:
            Nothing; the time is recorded when the block exits without an error.

        Raises:
            ValueError: For a phase not in `PHASES`.
        """
        if phase not in PHASES:
            raise ValueError(f'unknown load phase {phase!r}')
        started = time.perf_counter()
        yield
        self.add(table, phase, time.perf_counter() - started, step)

    def add(self, table: str, phase: str, seconds: float, step: str | None = None) -> None:
        """Record one step's time.

        Parameters:
            table: The table or view.
            phase: One of `PHASES`.
            seconds: The time.
            step: The step's name when it is not the phase's own.

        Raises:
            ValueError: For a phase not in `PHASES`.
        """
        if phase not in PHASES:
            raise ValueError(f'unknown load phase {phase!r}')
        steps = self.tables.setdefault(table, {})
        name = phase if step is None else step
        steps[name] = steps.get(name, 0.0) + seconds
        own = self.table_phases.setdefault(table, {})
        own[phase] = own.get(phase, 0.0) + seconds
        self.phases[phase] = self.phases.get(phase, 0.0) + seconds

    @property
    def total(self) -> float:
        """The seconds of every timed statement together."""
        return sum(self.phases.values())

    def metrics(self) -> dict[str, float]:
        """Return the timings as result metrics.

        Returns:
            ``brand_load.table.<table>.<step>_s`` for each step,
            ``brand_load.table.<table>.<phase>_s`` for each phase a table's steps ran in,
            ``brand_load.phase.<phase>_s`` for each phase that ran, and
            ``brand_load.total_s``.
        """
        metrics = {
            f'{METRIC_PREFIX}.table.{table}.{step}_s': seconds
            for table, steps in self.tables.items()
            for step, seconds in steps.items()
        }
        metrics.update(
            {
                f'{METRIC_PREFIX}.table.{table}.{phase}_s': seconds
                for table, phases in self.table_phases.items()
                for phase, seconds in phases.items()
            }
        )
        metrics.update(
            {f'{METRIC_PREFIX}.phase.{phase}_s': seconds for phase, seconds in self.phases.items()}
        )
        metrics[f'{METRIC_PREFIX}.total_s'] = self.total
        return metrics
