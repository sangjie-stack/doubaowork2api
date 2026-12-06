"""Per-API-key rate limiting and daily token budgets.

Windows are in-process sliding windows (single-process gateway).  Daily totals
are seeded from the request log on first use after a restart, then kept in
memory so enforcing a quota does not add a SQLite query to every request.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from .errors import GatewayError

WINDOW_SECONDS = 60.0
BEIJING_OFFSET = 8 * 3600


class KeyLimitError(GatewayError):
    status_code = 429
    error_type = "rate_limit_error"
    code = "key_rate_limit"

    def __init__(self, message: str, *, code: str, retry_after: float) -> None:
        super().__init__(message, code=code)
        self.retry_after = max(1.0, float(retry_after))


def day_start(timestamp: float | None = None) -> float:
    moment = time.time() if timestamp is None else timestamp
    shifted = moment + BEIJING_OFFSET
    return math.floor(shifted / 86400) * 86400 - BEIJING_OFFSET


def next_day_start(timestamp: float | None = None) -> float:
    return day_start(timestamp) + 86400


class KeyRateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[str, deque[float]] = {}
        self._tokens: dict[str, deque[tuple[float, int]]] = {}
        self._daily: dict[str, tuple[float, int]] = {}

    def check_and_reserve(
        self,
        key_id: str,
        *,
        rpm: int,
        tpm: int,
        daily_tokens: int,
        estimated_input: int,
        seed_daily: Callable[[float], int] | None = None,
    ) -> None:
        """Validate limits and reserve the request's estimated input tokens.

        Raises :class:`KeyLimitError` with a ``Retry-After`` hint.  On success
        the request timestamp and estimated input are recorded so concurrent
        requests see a consistent budget.
        """

        estimated = max(0, int(estimated_input))
        now = time.time()
        with self._lock:
            requests = self._requests.setdefault(key_id, deque())
            while requests and requests[0] <= now - WINDOW_SECONDS:
                requests.popleft()
            if rpm and len(requests) >= rpm:
                retry = WINDOW_SECONDS - (now - requests[0])
                raise KeyLimitError(
                    f"API Key 已达到每分钟 {rpm} 次请求的上限。",
                    code="key_rpm_limit",
                    retry_after=retry,
                )

            tokens = self._tokens.setdefault(key_id, deque())
            while tokens and tokens[0][0] <= now - WINDOW_SECONDS:
                tokens.popleft()
            if tpm:
                used = sum(item[1] for item in tokens)
                if used + estimated > tpm:
                    retry = WINDOW_SECONDS - (now - tokens[0][0]) if tokens else WINDOW_SECONDS
                    raise KeyLimitError(
                        f"API Key 已达到每分钟 {tpm} Token 的上限（当前窗口 {used}）。",
                        code="key_tpm_limit",
                        retry_after=retry,
                    )

            if daily_tokens:
                start = day_start(now)
                cached_day, total = self._daily.get(key_id, (0.0, 0))
                if cached_day != start:
                    total = 0
                    if seed_daily is not None:
                        try:
                            total = int(seed_daily(start))
                        except Exception:
                            total = 0
                if total + estimated > daily_tokens:
                    raise KeyLimitError(
                        f"API Key 已达到当日 {daily_tokens} Token 的额度。",
                        code="key_daily_token_limit",
                        retry_after=next_day_start(now) - now,
                    )
                self._daily[key_id] = (start, total + estimated)

            requests.append(now)
            if estimated:
                tokens.append((now, estimated))

    def record_actual(self, key_id: str, *, estimated_input: int, actual_total: int) -> None:
        """Adjust the reservation to the real usage once a request finishes."""

        delta = max(0, int(actual_total) - max(0, int(estimated_input)))
        if delta <= 0:
            return
        now = time.time()
        with self._lock:
            tokens = self._tokens.setdefault(key_id, deque())
            tokens.append((now, delta))
            start = day_start(now)
            cached_day, total = self._daily.get(key_id, (0.0, 0))
            if cached_day != start:
                total = delta
            else:
                total += delta
            self._daily[key_id] = (start, total)

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            return {
                key: {
                    "requests_last_minute": len([
                        stamp for stamp in stamps if stamp > now - WINDOW_SECONDS
                    ]),
                    "tokens_last_minute": sum(
                        value for stamp, value in self._tokens.get(key, ())
                        if stamp > now - WINDOW_SECONDS
                    ),
                    "tokens_today": self._daily.get(key, (0, 0))[1]
                    if self._daily.get(key, (0, 0))[0] == day_start(now) else 0,
                }
                for key, stamps in self._requests.items()
            }
