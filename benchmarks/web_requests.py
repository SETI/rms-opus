"""The requests a web run issues, and the checks on what they answered.

A `Client` issues requests with one cookie jar, as one browser would; `run_sequence`
issues a scenario's requests one after another, and `run_concurrency_half` has many
users issue the fan-out at once. `warm_every_worker` reissues a scenario's requests until
every gunicorn worker has served each of them, and `require_clean_scenario` refuses a
scenario a failed request or a memcached eviction left unmeasured. `WebRunError` is the
error of every step of a web run (`benchmarks.bench_web`).
"""

from __future__ import annotations

import concurrent.futures
import http.client
import http.cookiejar
import json
import math
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from benchmarks.web_scenarios import PAGE_LIMIT, Request, Scenario

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

#: Seconds a request may take before it counts as an error.
REQUEST_TIMEOUT_S = 3600.0

#: How many rounds the warm-up may take to have every worker serve every request.
WARMUP_MAX_ROUNDS = 50


class WebRunError(Exception):
    """Raised when a web run cannot be measured as asked."""


@dataclass
class RequestTiming:
    """One request as issued.

    Attributes:
        name: The request's name within its scenario.
        url: What was requested.
        started: When it started, from `time.perf_counter`.
        latency_s: How long it took to the last byte of the response.
        status: The HTTP status, or 0 when no response came.
        body: The response body, kept only where the harness reads it.
    """

    name: str
    url: str
    started: float
    latency_s: float
    status: int
    body: bytes = b''

    @property
    def failed(self) -> bool:
        """Whether the request counts as an error: no response, or a status of 400 up."""
        return self.status == 0 or self.status >= 400


class Client:
    """Issues requests to the application with one cookie jar, as one browser would."""

    def __init__(self, base_url: str) -> None:
        """Start a client with an empty cookie jar.

        Parameters:
            base_url: The server's root URL.
        """
        self.base_url = base_url
        self.jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def clone(self) -> Client:
        """Return a new client holding a copy of this one's cookies.

        Returns:
            The client, which sends the same session cookie as this one.
        """
        copy = Client(self.base_url)
        for cookie in self.jar:
            copy.jar.set_cookie(cookie)
        return copy

    def get(self, name: str, url: str) -> RequestTiming:
        """Issue one GET and read the whole response.

        ``Connection: close`` goes with every request, because gthread counts an idle
        keep-alive connection against a worker's connections.

        Parameters:
            name: The request's name.
            url: Its URL, relative to the server's root.

        Returns:
            Its timing and status.
        """
        request = urllib.request.Request(  # nosec B310 - a fixed http URL on 127.0.0.1
            f'{self.base_url}/{url}', headers={'Connection': 'close'}
        )
        started = time.perf_counter()
        status = 0
        body = b''
        try:
            with self._opener.open(request, timeout=REQUEST_TIMEOUT_S) as response:  # nosec B310 - http on 127.0.0.1
                body = response.read()
                status = response.status
        except urllib.error.HTTPError as err:
            body = err.read()
            status = err.code
        except (urllib.error.URLError, http.client.HTTPException, OSError):
            status = 0
        return RequestTiming(name, url, started, time.perf_counter() - started, status, body)


def result_count(timing: RequestTiming) -> int:
    """Read the count out of a result-count response.

    Parameters:
        timing: The response to ``__api/meta/result_count.json``.

    Returns:
        The count.

    Raises:
        WebRunError: If the request failed or the response holds no count.
    """
    if timing.failed:
        raise WebRunError(f'{timing.url} answered {timing.status}')
    return int(json.loads(timing.body)['data'][0]['result_count'])


#: What `run_sequence` can wrap each request in: given the request, its completed URL,
#: and a function that issues it, return what issuing it returned.
Around = Callable[[Request, str, Callable[[], RequestTiming]], RequestTiming]


def run_sequence(
    client: Client, scenario: Scenario, *, around: Around | None = None
) -> list[RequestTiming]:
    """Issue a scenario's requests one after another.

    A ``pages`` scenario's last-page request is completed from its untimed result
    count; a search with fewer than ten pages asks for its last page as the tenth.

    Parameters:
        client: The scenario's client.
        scenario: The scenario.
        around: Wraps each request, as the query capture does to log its statements,
            or None.

    Returns:
        Every request's timing, untimed ones included, in order.
    """
    timings: list[RequestTiming] = []
    last_page = 1
    for request in scenario.requests:
        url = request.url
        if scenario.last_page_of is not None:
            url = url.replace('{last}', str(last_page))
            if request.name == 'page_10':
                url = url.replace('page=10&', f'page={min(10, last_page)}&')

        def issue(name: str = request.name, url: str = url) -> RequestTiming:
            """Issue the request."""
            return client.get(name, url)

        timing = issue() if around is None else around(request, url, issue)
        timings.append(timing)
        if scenario.last_page_of is not None and request.name == 'build':
            last_page = max(1, math.ceil(result_count(timing) / PAGE_LIMIT))
    return timings


@dataclass
class ConcurrencyOutcome:
    """What one half of the concurrency scenario produced.

    Attributes:
        latencies: Every request's latency.
        failed: The requests that failed.
        throughput_per_s: Requests per second, from the first start to the last end.
        issued: Each request's client and URL, for the warm-up.
    """

    latencies: list[float] = field(default_factory=list)
    failed: list[RequestTiming] = field(default_factory=list)
    throughput_per_s: float = 0.0
    issued: list[tuple[Client, str]] = field(default_factory=list)


def run_concurrency_half(
    clients: Sequence[Client], searches: Sequence[str], fanout: Sequence[Request]
) -> ConcurrencyOutcome:
    """Have one simulated user per search issue its fan-out, all starting together.

    Parameters:
        clients: One client per user, and so one cookie jar and session each.
        searches: Each user's search, as a query string, in the clients' order.
        fanout: The fan-out's requests, with ``{search}`` for the search.

    Returns:
        The latencies, failures and throughput of every user's requests together.
    """
    barrier = threading.Barrier(len(searches))
    results: list[list[RequestTiming]] = [[] for _ in searches]

    def user(position: int) -> None:
        """Issue one user's fan-out once every user is ready."""
        client = clients[position]
        barrier.wait()
        for request in fanout:
            url = request.url.replace('{search}', searches[position])
            results[position].append(client.get(request.name, url))

    threads = [threading.Thread(target=user, args=(position,)) for position in range(len(searches))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    timings = [timing for user_timings in results for timing in user_timings]
    first = min(timing.started for timing in timings)
    last = max(timing.started + timing.latency_s for timing in timings)
    return ConcurrencyOutcome(
        latencies=[timing.latency_s for timing in timings],
        failed=[timing for timing in timings if timing.failed],
        throughput_per_s=len(timings) / (last - first) if last > first else 0.0,
        issued=[
            (clients[position], timing.url)
            for position, user_timings in enumerate(results)
            for timing in user_timings
        ],
    )


def require_clean_scenario(prefix: str, failed: Sequence[RequestTiming], evictions: int) -> None:
    """Refuse a scenario whose timings did not measure the work it asks for.

    A failed request usually answers sooner than a served one, so a change that broke a
    scenario would time as faster; an eviction means the harness memcached was too small
    for the scenario, so its cache state was not the one the run sets out to measure.

    Parameters:
        prefix: The scenario's metric prefix, ``web.<state>.<scenario>``.
        failed: The scenario's requests that failed.
        evictions: The memcached evictions during the scenario.

    Raises:
        WebRunError: If any request failed or memcached evicted anything.
    """
    if len(failed) > 0:
        first = failed[0]
        raise WebRunError(
            f'{prefix}: {len(failed)} request(s) failed; the first, {first.name} '
            f'({first.url}), answered {first.status or "nothing"}'
        )
    if evictions > 0:
        raise WebRunError(
            f'{prefix}: memcached evicted {evictions} item(s); raise memcached_mb in '
            'web.toml so the scenario fits'
        )


def issue_concurrently(tasks: Sequence[tuple[Client, str]], concurrency: int) -> int:
    """Issue requests, each from a copy of its client, so many at a time.

    Parameters:
        tasks: Each request's client, whose cookies it carries, and URL.
        concurrency: How many are in flight at once.

    Returns:
        How many failed.
    """
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        timings = list(pool.map(lambda task: task[0].clone().get('warm-up', task[1]), tasks))
    return sum(1 for timing in timings if timing.failed)


def warm_every_worker(
    issued: Sequence[tuple[Client, str]],
    *,
    workers: Sequence[int],
    concurrency: int,
    served_by: Callable[[], Mapping[str, set[int]]],
    issue: Callable[[Sequence[tuple[Client, str]], int], int],
) -> dict[str, int]:
    """Reissue a scenario's requests until every worker has served every one of them.

    Each round reissues each request some worker has not yet served, as many times as
    `concurrency` and with its own client's cookies, `concurrency` at a time, then asks
    again which workers have served what. With as many requests in flight as the server
    has request slots, no worker can take them all.

    Parameters:
        issued: Each request's client and URL, as the scenario issued them.
        workers: Every worker's process id.
        concurrency: The server's request slots, workers times threads.
        served_by: Returns which workers have served each path and query string.
        issue: Issues requests, so many at a time, and returns how many failed
            (`issue_concurrently`).

    Returns:
        The rounds it took and the requests it issued.

    Raises:
        WebRunError: If a warm-up request fails, or `WARMUP_MAX_ROUNDS` rounds leave a
            request some worker has not served.
    """
    clients: dict[str, Client] = {}
    for client, url in issued:
        clients.setdefault(url, client)
    requests = 0
    rounds = 0
    pending = unserved(list(clients), served_by(), workers)
    while len(pending) > 0:
        if rounds == WARMUP_MAX_ROUNDS:
            raise WebRunError(
                f'after {WARMUP_MAX_ROUNDS} warm-up rounds some worker has still not '
                f'served {pending[:5]}'
            )
        tasks = [(clients[url], url) for url in pending for _ in range(concurrency)]
        failed = issue(tasks, concurrency)
        requests += len(tasks)
        rounds += 1
        if failed > 0:
            raise WebRunError(f'{failed} warm-up requests failed')
        pending = unserved(list(clients), served_by(), workers)
    return {'rounds': rounds, 'requests': requests}


def unserved(
    urls: Sequence[str], served_by: Mapping[str, set[int]], workers: Sequence[int]
) -> list[str]:
    """Return the URLs some worker has not served yet.

    Parameters:
        urls: The URLs, relative to the server's root, as a client issues them.
        served_by: The workers that served each path and query string.
        workers: Every worker's process id.

    Returns:
        The URLs, in the order given, that at least one of the workers has not served.
    """
    every = set(workers)
    return [url for url in urls if not every <= served_by.get(f'/{url}', set())]
