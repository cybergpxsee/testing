#!/usr/bin/env python3
"""
資料來源層：Nasdaq → Yahoo → Stooq 三線降級 + 重試 + 時間預算

設計要點（對應舊版問題）：
- 舊版只吃 Nasdaq，且「HTTP 200 但 rows=0」（IBIT/HDRO/FIVG 這類）會直接靜默丟檔。
  現在這種情況視為「此來源沒有此標的」，換下一個來源，不重試、不浪費時間。
- 舊版每檔 30s timeout × 3 次退避，47 檔最壞情況約 20 分鐘，會撞上 job timeout。
  現在有 per-symbol 預算與 global 預算，超預算就停，讓已抓到的資料照常出報。
- Yahoo 對沒有瀏覽器 User-Agent 的請求會回 404（本機實測：預設 UA → 404，
  帶 UA → 200），所以 UA/Referer 是必要的，不是可選項。
- 所有來源都帶 60 天快取（可選），讓本地端重複渲染不用重複抓。

對外：fetch_ohlcv(symbol, assetclass, cfg, budget, cache_dir=None) -> list[dict]
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import random
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 每個來源一次取多少天的日線（日曆天），要足够覆蓋 history_days 個交易日
RANGE_DAYS = {"yahoo": 365, "stooq": 400}

NETWORK_ERRORS = (
    urllib.error.URLError,
    TimeoutError,
    OSError,
    json.JSONDecodeError,
    ValueError,
)


def log(msg: str, level: str = "INFO") -> None:
    prefix = {"INFO": "[INFO]", "WARN": "[WARN]", "ERROR": "[ERROR]"}[level]
    print(f"{prefix} {msg}", file=sys.stderr)


class FetchBudget:
    """全域抓取時間預算。超出後不再發起新請求，避免撞 job timeout。"""

    def __init__(self, total_seconds: float):
        self.total = total_seconds
        self.started = time.monotonic()

    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def left(self) -> float:
        return self.total - self.elapsed()

    def exhausted(self) -> bool:
        return self.left() <= 0

    def timeout_for(self, configured: float) -> float:
        """單次請求 timeout：取「設定值」與「剩餘預算」的較小者，至少 3 秒。"""
        return max(3.0, min(configured, self.left()))


class SourceMiss(Exception):
    """來源回 200 但沒有這個標的的資料（例如 Nasdaq 對 IBIT 回 rows=0）。"""


class TransientMiss(SourceMiss):
    """暫時性失敗（429/5xx/逾時）：要算進來源健康度，不該跟「無此標的」混为一谈。"""


class SourceHealth:
    """來源健康度：某來源連續多次連線失敗就熔斷，後續標的直接改用備援來源。

    本機實測 Nasdaq 單檔常要 8–11 秒、還會偶發 read timeout；
    沒有熔斷的話 50 檔會把時間預算全燒在同一個慢來源上。
    """

    def __init__(self, breaker_errors: int = 4):
        self.limit = max(1, int(breaker_errors))
        self._fails: dict[str, int] = {}
        self._open: set[str] = set()
        self._lock = threading.Lock()

    def is_open(self, name: str) -> bool:
        with self._lock:
            return name in self._open

    def record_fail(self, name: str) -> None:
        with self._lock:
            self._fails[name] = self._fails.get(name, 0) + 1
            if self._fails[name] >= self.limit and name not in self._open:
                self._open.add(name)
                log(f"來源 {name} 連續 {self._fails[name]} 次失敗 → 熔斷，改用備援來源", "WARN")

    def record_ok(self, name: str) -> None:
        with self._lock:
            self._fails[name] = 0


# ──────────────────────────────────────────────
# 共用 HTTP
# ──────────────────────────────────────────────
RETRYABLE_HTTP = (429, 500, 502, 503, 504)


def _http_get(url: str, budget: FetchBudget, *, timeout: float,
              headers: dict[str, str], max_retries: int,
              backoff_base: float, label: str) -> bytes:
    """抓 URL。

    區分兩種失敗（舊版一律換來源，結果一次 Yahoo 429 就能把整檔丢掉）：
      · 404 / 403 / 4xx（非 429）→ 這個來源沒有這個標的 → 換來源，不重試
      · 429 / 5xx / 連線逾時 → 暫時性 → 同一個來源退避＋抖動後重試
    """
    last_err: Exception | None = None
    for attempt in range(max_retries):
        if budget.exhausted():
            raise SourceMiss(f"{label} 中止：全域抓取預算已用盡（{budget.elapsed():.0f}s）")
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(
                req, timeout=budget.timeout_for(timeout)
            ) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code not in RETRYABLE_HTTP:
                raise SourceMiss(f"{label} HTTP {e.code}（來源無此標的/拒絕）") from e
            last_err = e
            wait = _retry_wait(e, attempt, backoff_base, budget)
            if attempt >= max_retries - 1:
                break
            log(f"{label} HTTP {e.code}（暫時性），{wait:.1f}s 後對同一來源重試", "WARN")
            time.sleep(wait)
        except NETWORK_ERRORS as e:
            last_err = e
            if attempt >= max_retries - 1:
                break
            sleep_time = min(_jitter(backoff_base * (attempt + 1)), max(budget.left() - 1, 0))
            if sleep_time <= 0:
                break
            log(f"{label} 第 {attempt + 1}/{max_retries} 次失敗：{e}，{sleep_time:.1f}s 後重試", "WARN")
            time.sleep(sleep_time)
    raise TransientMiss(f"{label} 暫時性失敗（重試 {max_retries} 次後）：{last_err}")


def _jitter(seconds: float) -> float:
    """加抖動：併發 worker 同時重試會自己把自己 rate limit。"""
    return seconds + random.uniform(0, 0.8)


def _retry_wait(e: urllib.error.HTTPError, attempt: int, backoff_base: float,
                budget: FetchBudget) -> float:
    """429 优先讀 Retry-After；拿不到就用退避＋抖動。"""
    hdr = (e.headers or {}).get("Retry-After", "")
    try:
        base = float(hdr) if hdr else _jitter(backoff_base * (attempt + 1))
    except (TypeError, ValueError):
        base = _jitter(backoff_base * (attempt + 1))
    return max(0.4, min(base, max(budget.left() - 1, 0.4)))


def _dedupe_sort(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """去重 + 按日期升序 + 去掉非正值（資料源偶發的脏值）。"""
    by_date: dict[str, dict[str, Any]] = {}
    for r in rows:
        try:
            if r["close"] <= 0 or r["volume"] < 0:
                continue
        except (KeyError, TypeError):
            continue
        by_date[r["date"]] = r
    return [by_date[d] for d in sorted(by_date)]


# ──────────────────────────────────────────────
# 來源 1：Nasdaq Historical API
# ──────────────────────────────────────────────
def fetch_nasdaq(symbol: str, assetclass: str, *, days: int, fromdate: str,
                 timeout: float, retries: int, backoff: float,
                 budget: FetchBudget) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode({
        "assetclass": assetclass,
        "fromdate": fromdate,
        "limit": str(days),
    })
    url = f"https://api.nasdaq.com/api/quote/{symbol}/historical?{params}"
    raw = _http_get(
        url, budget, timeout=timeout, max_retries=retries, backoff_base=backoff,
        label=f"nasdaq:{symbol}",
        headers={
            "User-Agent": BROWSER_UA,
            "Accept": "application/json",
            "Origin": "https://www.nasdaq.com",
            "Referer": "https://www.nasdaq.com/",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    payload = json.loads(raw.decode("utf-8"))
    data = (payload or {}).get("data")
    if not data or not data.get("tradesTable"):
        raise SourceMiss(f"nasdaq:{symbol} 回傳 data 為空")
    rows_raw = data["tradesTable"].get("rows") or []
    if not rows_raw:
        # 這正是舊版靜默掉檔的情境：HTTP 200，rows=0 → 此來源沒有此標的
        raise SourceMiss(f"nasdaq:{symbol} rows=0（來源無此標的歷史）")

    rows: list[dict[str, Any]] = []
    for row in reversed(rows_raw):
        try:
            rows.append({
                "date": dt.datetime.strptime(row["date"], "%m/%d/%Y").date().isoformat(),
                "open": float(str(row["open"]).replace(",", "").replace("$", "")),
                "high": float(str(row["high"]).replace(",", "").replace("$", "")),
                "low": float(str(row["low"]).replace(",", "").replace("$", "")),
                "close": float(str(row["close"]).replace(",", "").replace("$", "")),
                "volume": int(str(row["volume"]).replace(",", "").replace("$", "") or 0),
            })
        except (ValueError, TypeError, KeyError):
            continue
    return _dedupe_sort(rows)


# ──────────────────────────────────────────────
# 來源 2：Yahoo Finance chart v8
# ──────────────────────────────────────────────
def fetch_yahoo(symbol: str, *, timeout: float, retries: int, backoff: float,
                budget: FetchBudget) -> list[dict[str, Any]]:
    end = int(time.time())
    start = end - RANGE_DAYS["yahoo"] * 86400
    params = urllib.parse.urlencode({
        "period1": str(start), "period2": str(end),
        "interval": "1d", "events": "div,splits", "includePrePost": "false",
    })
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?{params}"
    raw = _http_get(
        url, budget, timeout=timeout, max_retries=retries, backoff_base=backoff,
        label=f"yahoo:{symbol}",
        headers={
            # 沒有瀏覽器 UA 時 Yahoo 會回 404（本機實測），這兩行是必要條件
            "User-Agent": BROWSER_UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://finance.yahoo.com/",
        },
    )
    payload = json.loads(raw.decode("utf-8"))
    chart = (payload or {}).get("chart") or {}
    if chart.get("error"):
        raise SourceMiss(f"yahoo:{symbol} {chart['error']}")
    result = (chart.get("result") or [{}])[0]
    ts = result.get("timestamp") or []
    quote = (result.get("indicators") or {}).get("quote") or [{}]
    if not ts or not quote:
        raise SourceMiss(f"yahoo:{symbol} 無 timestamp/quote")
    q = quote[0]

    rows: list[dict[str, Any]] = []
    for i, epoch in enumerate(ts):
        close = (q.get("close") or [None] * len(ts))[i]
        if close is None:
            continue
        rows.append({
            "date": dt.datetime.utcfromtimestamp(epoch).date().isoformat(),
            "open": q.get("open", [None] * len(ts))[i] or close,
            "high": q.get("high", [None] * len(ts))[i] or close,
            "low": q.get("low", [None] * len(ts))[i] or close,
            "close": float(close),
            "volume": int(q.get("volume", [None] * len(ts))[i] or 0),
        })
    if not rows:
        raise SourceMiss(f"yahoo:{symbol} 解析後 0 根")
    return _dedupe_sort(rows)


# ──────────────────────────────────────────────
# 來源 3：Stooq CSV
# ──────────────────────────────────────────────
def fetch_stooq(symbol: str, *, timeout: float, retries: int, backoff: float,
                budget: FetchBudget) -> list[dict[str, Any]]:
    stooq_sym = symbol.lower() + ".us"
    url = f"https://stooq.com/q/d/l/?s={urllib.parse.quote(stooq_sym)}&i=d"
    raw = _http_get(
        url, budget, timeout=timeout, max_retries=retries, backoff_base=backoff,
        label=f"stooq:{symbol}",
        headers={"User-Agent": BROWSER_UA, "Accept": "text/csv,*/*"},
    )
    text = raw.decode("utf-8", errors="replace").strip()
    # Stooq 在部分環境會被 JS challenge 擋（回 HTML），此時視為來源不可用
    if not text or text.lstrip().startswith(("<", "No such symbol", "Exceeded")):
        raise SourceMiss(f"stooq:{symbol} 非 CSV 回應")
    reader = csv.DictReader(io.StringIO(text))
    rows: list[dict[str, Any]] = []
    for rec in reader:
        try:
            close = float(str(rec["Close"]).replace(",", ""))
            rows.append({
                "date": str(rec["Date"])[:10],
                "open": float(str(rec["Open"]).replace(",", "")),
                "high": float(str(rec["High"]).replace(",", "")),
                "low": float(str(rec["Low"]).replace(",", "")),
                "close": close,
                "volume": int(str(rec.get("Volume", "0")).replace(",", "") or 0),
            })
        except (ValueError, TypeError, KeyError):
            continue
    if not rows:
        raise SourceMiss(f"stooq:{symbol} CSV 無有效列")
    return _dedupe_sort(rows)


# ──────────────────────────────────────────────
# 對外主函數
# ──────────────────────────────────────────────
def _try_source(name: str, symbol: str, assetclass: str, *, days: int, fromdate: str,
                timeout: float, retries: int, backoff: float,
                budget: FetchBudget) -> tuple[list[dict[str, Any]], str]:
    if name == "nasdaq":
        return fetch_nasdaq(symbol, assetclass, days=days, fromdate=fromdate,
                            timeout=timeout, retries=retries, backoff=backoff, budget=budget), name
    if name == "yahoo":
        return fetch_yahoo(symbol, timeout=timeout, retries=retries, backoff=backoff, budget=budget), name
    if name == "stooq":
        return fetch_stooq(symbol, timeout=timeout, retries=retries, backoff=backoff, budget=budget), name
    raise SourceMiss(f"未知來源 {name}")


def fetch_ohlcv(symbol: str, assetclass: str, sources_cfg: dict, *,
                days: int, fromdate: str, budget: FetchBudget,
                cache_dir: Path | None = None,
                health: SourceHealth | None = None,
                extra_retries: int = 0,
                cache_ttl_days: int = 60) -> tuple[list[dict[str, Any]], str]:
    """
    回傳 (rows, source_name)。rows 依日期升序。
    全部來源都失敗時回傳 ([], "none")，由上層決定要不要丟檔 —— 不再丟例外。
    extra_retries: 關鍵標的（SPY/TLT/HYG…）可以多跑一轮來源鏈，
                   避免某一來源偶發超時就把整條資金流向判定掏空。
    """
    timeout = sources_cfg.get("timeout_seconds", 8)
    retries = sources_cfg.get("max_retries_per_source", 1)
    backoff = sources_cfg.get("retry_backoff_base", 0.5)
    order = sources_cfg.get("order", ["yahoo", "nasdaq", "stooq"])
    assetclass_map = sources_cfg.get("assetclass_map", {"stocks": "stocks", "etf": "etf"})

    # 快取（本地重複渲染時省掉網路時間；CI 不帶 cache_dir 就不會用）
    if cache_dir is not None:
        cache_file = cache_dir / f"{symbol}.json"
        if cache_file.exists():
            try:
                blob = json.loads(cache_file.read_text(encoding="utf-8"))
                age_days = (dt.date.today() - dt.date.fromisoformat(blob["fetched_on"])).days
                if age_days <= cache_ttl_days and blob.get("rows"):
                    return blob["rows"], blob.get("source", "cache")
            except (ValueError, KeyError, TypeError):
                pass

    def _one_pass() -> tuple[list[dict[str, Any]] | None, str, list[str]]:
        errs: list[str] = []
        for src in order:
            if budget.exhausted():
                errs.append(f"{src}: 預算用盡，未嘗試")
                break
            if health is not None and health.is_open(src):
                errs.append(f"{src}: 已熔斷，跳過")
                continue
            ac = assetclass_map.get(assetclass, "etf")
            try:
                rows, used = _try_source(src, symbol, ac, days=days, fromdate=fromdate,
                                         timeout=timeout, retries=retries, backoff=backoff,
                                         budget=budget)
                if health is not None:
                    health.record_ok(src)
            except TransientMiss as e:
                # 429/5xx/逾時：暫時性 → 算進熔斷計數，讓後續標的别再砸在同一個慢來源
                errs.append(str(e))
                if health is not None:
                    health.record_fail(src)
                continue
            except SourceMiss as e:
                # 「來源沒這個標的」不算連通性問題，不影響熔斷判斷
                errs.append(str(e))
                continue
            except Exception as e:  # 單來源的解析意外也不該讓整支腳本掛掉
                errs.append(f"{src}: 未預期錯誤 {e}")
                if health is not None:
                    health.record_fail(src)
                continue

            if len(rows) < days and len(rows) < 25:
                errs.append(f"{src}: 僅 {len(rows)} 根，不足")
                continue

            if cache_dir is not None:
                cache_dir.mkdir(parents=True, exist_ok=True)
                (cache_dir / f"{symbol}.json").write_text(
                    json.dumps({"fetched_on": dt.date.today().isoformat(),
                                "source": used, "rows": rows}, ensure_ascii=False),
                    encoding="utf-8",
                )
            if used != order[0]:
                log(f"{symbol} 改用備援來源 {used}（已試過：{'; '.join(errs) or '無'}）", "WARN")
            return rows, used, errs
        return None, "none", errs

    last_errors: list[str] = []
    for attempt in range(1 + int(extra_retries)):
        rows, used, last_errors = _one_pass()
        if rows is not None:
            return rows, used
        if attempt < int(extra_retries):
            log(f"{symbol} 第一轮未取到（關鍵標的），再跑一次來源鏈", "WARN")
            time.sleep(1.0)

    log(f"{symbol} 所有來源皆失敗：{' | '.join(last_errors)}", "ERROR")
    return [], "none"


def fetch_all(symbols: list[str], assetclass_map_symbols: dict[str, str],
              sources_cfg: dict, *, days: int, fromdate: str,
              budget: FetchBudget, cache_dir: Path | None = None
              ) -> dict[str, tuple[list[dict[str, Any]], str]]:
    """
    併發抓取。回傳 {symbol: (rows, source)}。
    併發是必要的：本機實測 Nasdaq 單檔 8–11 秒，50 檔依序抓會超過 7 分鐘。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    health = SourceHealth(int(sources_cfg.get("circuit_breaker_errors", 4)))
    workers = max(1, int(sources_cfg.get("max_workers", 4)))
    critical = set(sources_cfg.get("critical_symbols", []))
    extra = int(sources_cfg.get("critical_extra_retries", 1))
    out: dict[str, tuple[list[dict[str, Any]], str]] = {}
    log(f"併發抓取：{len(symbols)} 檔，workers={workers}，預算 {budget.total:.0f}s，"
        f"關鍵標的 {len(critical)} 檔（可多跑一轮來源鏈）")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(fetch_ohlcv, sym, assetclass_map_symbols[sym], sources_cfg,
                        days=days, fromdate=fromdate, budget=budget,
                        cache_dir=cache_dir, health=health,
                        extra_retries=extra if sym in critical else 0): sym
            for sym in symbols
        }
        for fut in as_completed(futures):
            sym = futures[fut]
            try:
                out[sym] = fut.result()
            except Exception as e:  # noqa: BLE001 - 單檔例外不能拖垮整批
                log(f"{sym} 抓取執行器例外：{e}", "ERROR")
                out[sym] = ([], "none")

    # 第二輪：把第一輪沒拿到的標的依序再抓一次（錯開時間、避開 rate limit 窗口）。
    # 併發下 Yahoo 會偶發 429，實測 BOTZ/CIBR/DBC/ARKx 等 8 檔第一輪全敗、
    # 但依序單抓全部成功 —— 沒有這一輪就會每天少幾列卻没人知道原因。
    failed = [s for s, (rows, _) in out.items() if not rows and s not in critical]
    if failed and not budget.exhausted():
        log(f"第二輪補抓 {len(failed)} 檔：{', '.join(sorted(failed))}")
        for sym in sorted(failed):
            if budget.exhausted():
                log("第二輪中止：全域預算用盡", "ERROR")
                break
            time.sleep(0.4)
            rows, used = fetch_ohlcv(sym, assetclass_map_symbols[sym], sources_cfg,
                                     days=days, fromdate=fromdate, budget=budget,
                                     cache_dir=cache_dir, health=health, extra_retries=1)
            if rows:
                out[sym] = (rows, used)
                log(f"{sym} 第二輪補抓成功（來源 {used}）")
    return out
