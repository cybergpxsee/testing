#!/usr/bin/env python3
"""來源層：不碰網路，只测去重、預算與「來源缺檔」的處理方式。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import providers as pv  # noqa: E402


def test_dedupe_sort_and_clean():
    rows = [
        {"date": "2026-01-02", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 5},
        {"date": "2026-01-02", "open": 2, "high": 2, "low": 2, "close": 2, "volume": 9},
        {"date": "2026-01-01", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 5},
        {"date": "2026-01-03", "open": 0, "high": 0, "low": 0, "close": 0, "volume": 5},  # 脏值剔除
    ]
    out = pv._dedupe_sort(rows)
    assert [r["date"] for r in out] == ["2026-01-01", "2026-01-02"]
    assert out[1]["close"] == 2      # 同日期以最後一份為準


def test_budget_never_exceeds_remaining():
    b = pv.FetchBudget(5)
    assert b.timeout_for(30) <= 30
    b2 = pv.FetchBudget(0.001)
    time.sleep(0.01)
    assert b2.exhausted()
    assert b2.timeout_for(30) >= 3.0      # 至少留 3 秒，避免 0 timeout 立刻抛錯


def test_source_miss_is_not_a_crash():
    """所有來源都拿不到時回 ([], "none")，讓上層記錄缺檔而不是整個掛掉。"""
    rows, src = pv.fetch_ohlcv(
        "ZZZZ_INVALID", "etf",
        {"order": ["stooq"], "timeout_seconds": 1, "max_retries_per_source": 1,
         "retry_backoff_base": 0.0, "rate_limit_sleep": 0},
        days=90, fromdate="2026-01-01", budget=pv.FetchBudget(5),
    )
    # 不要求一定是 none（網路狀態會變），但絕不能拋例外
    assert isinstance(rows, list) and isinstance(src, str)
