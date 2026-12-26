"""A MySQL probe session refuses a pool its restarts would change, before anything is recorded.

The server stand-in and the pool sizes are those of ``tests/benchmarks/test_restart_pool_guards.py``.
"""

from __future__ import annotations

import pytest

from benchmarks import bench_server
from benchmarks.app_servers import ServerError
from benchmarks.brand_probe._targets import MysqlTarget
from tests.benchmarks.test_restart_pool_guards import DEDICATED_POOL, SCOPED_POOL, _Server


def _probe_target(monkeypatch: pytest.MonkeyPatch, pool: int) -> MysqlTarget:
    """Return a MySQL probe target on a server in its scope running with `pool`."""
    monkeypatch.setattr(bench_server, 'server_environment', lambda _server: {'recorded': True})
    return MysqlTarget(_Server(scoped=True, pool=pool), None, 'bench_x')  # type: ignore[arg-type]


def test_a_mysql_probe_session_refuses_a_pool_its_cold_starts_would_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe session restarts the server in its scope for each cold pass."""
    target = _probe_target(monkeypatch, DEDICATED_POOL)
    with pytest.raises(ServerError, match=f'innodb_buffer_pool_size {DEDICATED_POOL}'):
        target.environment()


def test_a_mysql_probe_session_records_the_pool_its_cold_starts_give(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server started in its scope is recorded as it runs."""
    assert _probe_target(monkeypatch, SCOPED_POOL).environment() == {'recorded': True}
