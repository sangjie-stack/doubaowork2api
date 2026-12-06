"""In-process Prometheus metrics.

The gateway is a single process (SQLite state, in-memory sessions), so a tiny
lock-protected registry is enough and avoids a prometheus_client dependency.
Labels are deliberately low-cardinality: route group, status code and model.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import Any, Iterable

BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0)

ROUTE_GROUPS = (
    ("/v1/chat/completions", "chat"),
    ("/v1/responses", "responses"),
    ("/v1/messages", "messages"),
    ("/v1/models", "models"),
    ("/admin", "admin"),
    ("/metrics", "metrics"),
    ("/health", "health"),
    ("/readyz", "health"),
    ("/livez", "health"),
)


def route_group(path: str) -> str:
    for prefix, name in ROUTE_GROUPS:
        if path == prefix or path.startswith(prefix + "/") or path.startswith(prefix + "?"):
            return name
    if path == "/":
        return "ui"
    if path.startswith("/ui-assets/"):
        return "ui"
    return "other"


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[tuple[str, str], int] = defaultdict(int)
        self._durations: dict[tuple[str, float], int] = defaultdict(int)
        self._duration_sum: dict[str, float] = defaultdict(float)
        self._duration_count: dict[str, int] = defaultdict(int)
        self._tokens: dict[str, int] = defaultdict(int)
        self._rate_limited: dict[str, int] = defaultdict(int)
        self._errors: dict[tuple[str, str], int] = defaultdict(int)
        self._queue_wait_sum = 0.0
        self._queue_wait_count = 0
        self._queue_wait_buckets: dict[float, int] = defaultdict(int)
        self._inflight = 0
        self._account_attempts: dict[str, int] = defaultdict(int)
        self._provider_requests: dict[tuple[str, str], int] = defaultdict(int)

    # -- request lifecycle -------------------------------------------------
    def begin_request(self) -> None:
        with self._lock:
            self._inflight += 1

    def end_request(self, route: str, status: int, seconds: float) -> None:
        key = (route, str(status))
        with self._lock:
            self._requests[key] += 1
            self._duration_sum[route] += seconds
            self._duration_count[route] += 1
            for bucket in BUCKETS:
                if seconds <= bucket:
                    self._durations[(route, bucket)] += 1
            self._inflight = max(0, self._inflight - 1)

    def observe_queue(self, seconds: float) -> None:
        with self._lock:
            self._queue_wait_sum += seconds
            self._queue_wait_count += 1
            for bucket in BUCKETS:
                if seconds <= bucket:
                    self._queue_wait_buckets[bucket] += 1

    # -- domain counters ---------------------------------------------------
    def record_tokens(self, *, prompt: int, completion: int, reasoning: int = 0, model: str = "") -> None:
        with self._lock:
            self._tokens["prompt"] += max(0, int(prompt))
            self._tokens["completion"] += max(0, int(completion))
            self._tokens["reasoning"] += max(0, int(reasoning))
            self._tokens["total"] += max(0, int(prompt)) + max(0, int(completion))

    def record_rate_limited(self, scope: str) -> None:
        with self._lock:
            self._rate_limited[scope] += 1

    def record_error(self, code: str, kind: str = "gateway") -> None:
        with self._lock:
            self._errors[(kind, code or "unknown")] += 1

    def record_account_attempt(self, account_id: str) -> None:
        with self._lock:
            self._account_attempts[account_id] += 1

    def record_provider(self, provider_id: str, status: str) -> None:
        with self._lock:
            self._provider_requests[(provider_id, str(status) or "unknown")] += 1

    @property
    def inflight(self) -> int:
        with self._lock:
            return self._inflight

    # -- rendering ---------------------------------------------------------
    def render(self, pool: Any) -> str:
        lines: list[str] = []
        with self._lock:
            requests = dict(self._requests)
            durations = dict(self._durations)
            duration_sum = dict(self._duration_sum)
            duration_count = dict(self._duration_count)
            tokens = dict(self._tokens)
            limited = dict(self._rate_limited)
            errors = dict(self._errors)
            queue_sum = self._queue_wait_sum
            queue_count = self._queue_wait_count
            queue_buckets = dict(self._queue_wait_buckets)
            attempts = dict(self._account_attempts)
            provider_requests = dict(self._provider_requests)
            inflight = self._inflight

        lines += [
            "# HELP gateway_requests_total HTTP requests handled by the gateway.",
            "# TYPE gateway_requests_total counter",
        ]
        for (route, status), value in sorted(requests.items()):
            lines.append(f'gateway_requests_total{{route="{route}",status="{status}"}} {value}')

        lines += [
            "# HELP gateway_request_duration_seconds End-to-end gateway latency.",
            "# TYPE gateway_request_duration_seconds histogram",
        ]
        for route in sorted(duration_count):
            for bucket in BUCKETS:
                value = durations.get((route, bucket), 0)
                lines.append(
                    f'gateway_request_duration_seconds_bucket{{route="{route}",le="{bucket:g}"}} {value}'
                )
            lines.append(
                f'gateway_request_duration_seconds_bucket{{route="{route}",le="+Inf"}} {duration_count[route]}'
            )
            lines.append(
                f'gateway_request_duration_seconds_sum{{route="{route}"}} {duration_sum[route]:.6f}'
            )
            lines.append(
                f'gateway_request_duration_seconds_count{{route="{route}"}} {duration_count[route]}'
            )

        lines += [
            "# HELP gateway_inflight_requests Requests currently executing.",
            "# TYPE gateway_inflight_requests gauge",
            f"gateway_inflight_requests {inflight}",
        ]

        lines += [
            "# HELP gateway_tokens_total Token counts by kind (estimated when marked).",
            "# TYPE gateway_tokens_total counter",
        ]
        for kind, value in sorted(tokens.items()):
            lines.append(f'gateway_tokens_total{{kind="{kind}"}} {value}')

        lines += [
            "# HELP gateway_rate_limited_total Requests rejected locally by a limit.",
            "# TYPE gateway_rate_limited_total counter",
        ]
        for scope, value in sorted(limited.items()):
            lines.append(f'gateway_rate_limited_total{{scope="{scope}"}} {value}')

        lines += [
            "# HELP gateway_errors_total Gateway errors by code.",
            "# TYPE gateway_errors_total counter",
        ]
        for (kind, code), value in sorted(errors.items()):
            lines.append(f'gateway_errors_total{{kind="{kind}",code="{code}"}} {value}')

        lines += [
            "# HELP gateway_account_queue_wait_seconds Time spent waiting for an account slot.",
            "# TYPE gateway_account_queue_wait_seconds histogram",
        ]
        for bucket in BUCKETS:
            lines.append(
                f'gateway_account_queue_wait_seconds_bucket{{le="{bucket:g}"}} {queue_buckets.get(bucket, 0)}'
            )
        lines.append(
            f'gateway_account_queue_wait_seconds_bucket{{le="+Inf"}} {queue_count}'
        )
        lines.append(f"gateway_account_queue_wait_seconds_sum {queue_sum:.6f}")
        lines.append(f"gateway_account_queue_wait_seconds_count {queue_count}")

        lines += [
            "# HELP gateway_account_attempts_total Upstream attempts per account.",
            "# TYPE gateway_account_attempts_total counter",
        ]
        for account_id, value in sorted(attempts.items()):
            lines.append(f'gateway_account_attempts_total{{account="{account_id}"}} {value}')

        lines += [
            "# HELP gateway_provider_requests_total External provider attempts by status.",
            "# TYPE gateway_provider_requests_total counter",
        ]
        for (provider_id, status), value in sorted(provider_requests.items()):
            lines.append(
                f'gateway_provider_requests_total{{provider="{provider_id}",status="{status}"}} {value}'
            )

        states: dict[str, int] = defaultdict(int)
        inflight_by_account = 0
        for account in getattr(pool, "accounts", []):
            states[account.public_dict()["state"]] += 1
            inflight_by_account += account.in_flight
        lines += [
            "# HELP gateway_accounts Doubao accounts by state.",
            "# TYPE gateway_accounts gauge",
        ]
        for state, value in sorted(states.items()):
            lines.append(f'gateway_accounts{{state="{state}"}} {value}')
        lines += [
            "# HELP gateway_account_inflight In-flight upstream requests across accounts.",
            "# TYPE gateway_account_inflight gauge",
            f"gateway_account_inflight {inflight_by_account}",
        ]
        return "\n".join(lines) + "\n"


def render_openai_metrics(metrics: Metrics, pool: Any) -> str:
    """Alias kept for callers that want an explicit name."""
    return metrics.render(pool)
