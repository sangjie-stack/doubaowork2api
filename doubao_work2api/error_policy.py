"""Failure classification shared by the scheduler and the request service.

The upstream is a private endpoint: a single 5xx or an empty completion is not
evidence that an account is broken.  Cooling an account for a fixed minute on
every such event makes a one-account pool unavailable for a minute after a
hiccup, which is the opposite of production behaviour.  This module maps the
exception type to a retry decision and a cooldown that grows only when the same
account keeps failing.
"""

from __future__ import annotations

from .errors import (
    UpstreamAuthError,
    UpstreamChallengeError,
    UpstreamError,
    UpstreamRateLimitError,
)

# Codes that mean "the request did not complete, try again".  They are safe to
# retry on the same account when nothing has been emitted to the client yet.
RETRYABLE_CODES = frozenset(
    {
        "empty_response",
        "upstream_timeout",
        "upstream_incomplete_reply",
        "upstream_stream_error",
        "invalid_upstream_event",
        "upstream_frame_too_large",
        "network_error",
    }
)


def retry_after_seconds(exc: BaseException) -> float:
    value = getattr(exc, "retry_after", 0) or 0
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def retryable(exc: BaseException) -> bool:
    """Whether the caller may try another account after this failure."""
    if isinstance(exc, (UpstreamAuthError, UpstreamChallengeError)):
        return True
    if isinstance(exc, UpstreamRateLimitError):
        return True
    if isinstance(exc, OSError):
        return True
    if not isinstance(exc, UpstreamError):
        return False
    code = str(getattr(exc, "code", "") or "")
    if code in RETRYABLE_CODES:
        return True
    return code.isdigit() and 500 <= int(code) < 600


def cooldown_seconds(
    exc: BaseException, *, base: float, failures: int = 0, default: float = 15.0
) -> float:
    """Return a cooldown in seconds for a retryable failure.

    ``failures`` is the account's consecutive-failure count *before* this
    failure.  The first transient error gets a short pause, and repeated
    errors back off exponentially up to 15 minutes.
    """

    if isinstance(exc, UpstreamRateLimitError):
        hinted = retry_after_seconds(exc)
        return _clamp(max(hinted, base), 5.0, 900.0)
    if isinstance(exc, OSError):
        return _clamp(max(base / 4.0, 5.0) * (2 ** min(failures, 4)), 5.0, 180.0)
    code = str(getattr(exc, "code", "") or "")
    if code == "empty_response":
        return _clamp(max(3.0, base / 10.0), 3.0, 30.0)
    if code in {"upstream_timeout", "upstream_incomplete_reply"}:
        return _clamp(max(base / 3.0, 5.0) * (2 ** min(failures, 3)), 5.0, 300.0)
    if code.isdigit() and 500 <= int(code) < 600:
        return _clamp(max(base / 2.0, 5.0) * (2 ** min(failures, 4)), 5.0, 300.0)
    return _clamp(base * (2 ** min(failures, 3)), 5.0, 900.0)


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return float(min(maximum, max(minimum, value)))
