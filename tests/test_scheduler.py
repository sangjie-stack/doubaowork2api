import asyncio

import pytest

from doubao_work2api.accounts import Account, AccountPool
from doubao_work2api.error_policy import cooldown_seconds, retryable
from doubao_work2api.errors import (
    AccountBusyError,
    UpstreamError,
    UpstreamRateLimitError,
)


def make_pool(tmp_path, *, cap=0, queue=0.0, count=1):
    pool = AccountPool(
        tmp_path,
        cooldown_seconds=60,
        account_max_concurrent=cap,
        queue_timeout_seconds=queue,
    )
    pool._accounts = [
        Account(id=f"a{index}", cookies={"sessionid": f"s{index}"}, device_id="d", web_id="w")
        for index in range(count)
    ]
    return pool


async def test_queue_waits_for_capacity_instead_of_failing(tmp_path):
    pool = make_pool(tmp_path, cap=1, queue=1.0)
    first = await pool.acquire()
    waiter = asyncio.create_task(pool.acquire())
    await asyncio.sleep(0.1)
    assert not waiter.done()
    await pool.release(first)
    second = await asyncio.wait_for(waiter, timeout=1.0)
    assert second is first
    assert second.in_flight == 1


async def test_fail_fast_when_queue_budget_is_zero(tmp_path):
    pool = make_pool(tmp_path, cap=1, queue=0.0)
    await pool.acquire()
    with pytest.raises(AccountBusyError):
        await pool.acquire()


async def test_least_inflight_selection(tmp_path):
    pool = make_pool(tmp_path, cap=0, count=2)
    first = await pool.acquire()
    second = await pool.acquire()
    assert {first.id, second.id} == {"a0", "a1"}
    third = await pool.acquire()
    assert third.id == first.id


def test_error_policy_rate_limit_honours_retry_after():
    error = UpstreamRateLimitError("limited", code="429")
    error.retry_after = 120
    assert cooldown_seconds(error, base=60) == 120


def test_error_policy_transient_backoff_and_empty_response():
    assert cooldown_seconds(UpstreamError("boom", code="500"), base=60) == 30
    assert cooldown_seconds(UpstreamError("boom", code="500"), base=60, failures=2) == 120
    assert cooldown_seconds(UpstreamError("empty", code="empty_response"), base=60) == 6
    assert retryable(UpstreamError("empty", code="empty_response"))
    assert not retryable(UpstreamError("bad request", code="400"))
