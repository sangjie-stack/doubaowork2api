import time

import pytest

from doubao_work2api.ratelimit import KeyLimitError, KeyRateLimiter, day_start, next_day_start


def test_rpm_limit_and_retry_after():
    limiter = KeyRateLimiter()
    limiter.check_and_reserve("k", rpm=2, tpm=0, daily_tokens=0, estimated_input=0)
    limiter.check_and_reserve("k", rpm=2, tpm=0, daily_tokens=0, estimated_input=0)
    with pytest.raises(KeyLimitError) as raised:
        limiter.check_and_reserve("k", rpm=2, tpm=0, daily_tokens=0, estimated_input=0)
    assert raised.value.code == "key_rpm_limit"
    assert raised.value.status_code == 429
    assert 1 <= raised.value.retry_after <= 60


def test_tpm_counts_reserved_input_and_actual_usage():
    limiter = KeyRateLimiter()
    limiter.check_and_reserve("k", rpm=0, tpm=100, daily_tokens=0, estimated_input=60)
    limiter.record_actual("k", estimated_input=60, actual_total=90)
    with pytest.raises(KeyLimitError) as raised:
        limiter.check_and_reserve("k", rpm=0, tpm=100, daily_tokens=0, estimated_input=20)
    assert raised.value.code == "key_tpm_limit"
    # 60 reserved + 30 adjustment = 90; another 20 would exceed 100.
    limiter.check_and_reserve("k", rpm=0, tpm=100, daily_tokens=0, estimated_input=10)


def test_daily_budget_seeds_from_store_and_resets():
    limiter = KeyRateLimiter()
    start = day_start()
    with pytest.raises(KeyLimitError) as raised:
        limiter.check_and_reserve(
            "k", rpm=0, tpm=0, daily_tokens=100, estimated_input=5,
            seed_daily=lambda since: 96 if since == start else 0,
        )
    assert raised.value.code == "key_daily_token_limit"
    assert raised.value.retry_after > 0
    assert next_day_start() > time.time()


def test_daily_budget_survives_restart_by_seeding():
    limiter = KeyRateLimiter()
    limiter.check_and_reserve("k", rpm=0, tpm=0, daily_tokens=1000, estimated_input=100)
    limiter.record_actual("k", estimated_input=100, actual_total=200)
    restarted = KeyRateLimiter()
    with pytest.raises(KeyLimitError):
        restarted.check_and_reserve(
            "k", rpm=0, tpm=0, daily_tokens=300, estimated_input=150,
            seed_daily=lambda _: 200,
        )


def test_unlimited_key_never_raises():
    limiter = KeyRateLimiter()
    for _ in range(50):
        limiter.check_and_reserve("k", rpm=0, tpm=0, daily_tokens=0, estimated_input=10_000)
