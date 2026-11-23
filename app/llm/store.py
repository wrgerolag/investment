"""审计与缓存的存储层（数据库 / 内存两种实现）。

为什么存储要可替换、且必须"允许失败"
------------------------------------
1. **离线测试**：本项目绝大多数测试不连 PostgreSQL。网关必须能在纯内存下被验证，
   否则"可回放"这条最重要的性质就只能靠人工检查。
2. **数据库故障不能拖垮业务**：存储层每个方法都自带兜底——失败只警告一次，
   业务用规则值继续（docs/LLM_PRD.md §13 降级矩阵）。

数据库实现的两条纪律
--------------------
* `llm_call` **只追加**：审计表不可更新，否则历史成本与降级率就不可信了。
* `llm_cache` **同一 key 只写一次**（`ON CONFLICT DO NOTHING`）：
  第一次的响应被冻结。即使模型今天给出不同答案，回放也必须读到当时那个。
"""

from __future__ import annotations

import threading
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from typing import Any, Protocol

from loguru import logger

from app.llm.types import CacheEntry, CallRecord


class LLMStore(Protocol):
    """网关需要的存储能力（4 个方法，别的一概不需要）。"""

    def get_cached(self, cache_key: str) -> CacheEntry | None:
        """读缓存；没有/读失败返回 None。"""

    def put_cached(
        self,
        cache_key: str,
        *,
        task: str,
        provider: str,
        model: str,
        prompt_version: str,
        request_json: str,
        entry: CacheEntry,
    ) -> None:
        """写缓存；**已存在则不覆盖**。"""

    def log_call(self, record: CallRecord) -> None:
        """写审计（只追加）。"""

    def cost_on(self, day: date) -> float:
        """某一天已花费的估算成本（元）。"""


# ---------------------------------------------------------------------------
# 内存实现（测试用）
# ---------------------------------------------------------------------------


class MemoryLLMStore:
    """纯内存存储：不连库、不联网，用于离线测试与小样本试验。"""

    def __init__(self) -> None:
        self._cache: dict[str, CacheEntry] = {}
        self._calls: list[CallRecord] = []
        self._lock = threading.Lock()

    # -- 查询（测试断言用）------------------------------------------------

    @property
    def calls(self) -> list[CallRecord]:
        with self._lock:
            return list(self._calls)

    @property
    def cache(self) -> dict[str, CacheEntry]:
        with self._lock:
            return dict(self._cache)

    # -- LLMStore ----------------------------------------------------------

    def get_cached(self, cache_key: str) -> CacheEntry | None:
        with self._lock:
            return self._cache.get(cache_key)

    def put_cached(
        self,
        cache_key: str,
        *,
        task: str,
        provider: str,
        model: str,
        prompt_version: str,
        request_json: str,
        entry: CacheEntry,
    ) -> None:
        with self._lock:
            self._cache.setdefault(cache_key, entry)  # 冻结第一次的响应

    def log_call(self, record: CallRecord) -> None:
        with self._lock:
            self._calls.append(record)

    def cost_on(self, day: date) -> float:
        with self._lock:
            return round(
                sum(r.cost_cny for r in self._calls if r.called_at.date() == day),
                6,
            )

    def summary(self, days: int = 7) -> list[dict[str, Any]]:
        """按任务聚合（与数据库实现同口径，便于测试对比）。"""
        since = datetime.now() - timedelta(days=days)
        buckets: dict[str, dict[str, Any]] = {}
        with self._lock:
            for record in self._calls:
                if record.called_at < since:
                    continue
                item = buckets.setdefault(
                    record.task,
                    {"task": record.task, "calls": 0, "cache_hits": 0, "fallbacks": 0, "cost_cny": 0.0},
                )
                item["calls"] += 1
                item["cache_hits"] += int(record.cache_hit)
                item["fallbacks"] += int(record.fallback)
                item["cost_cny"] = round(item["cost_cny"] + record.cost_cny, 6)
        return sorted(buckets.values(), key=lambda row: (-row["calls"], row["task"]))

    def cache_size(self) -> int:
        with self._lock:
            return len(self._cache)


# ---------------------------------------------------------------------------
# 数据库实现
# ---------------------------------------------------------------------------


class DbLLMStore:
    """PostgreSQL 存储（`llm_call` / `llm_cache`）。

    引擎**懒加载**：`afc llm doctor` 在数据库没初始化时也必须能跑——
    不能因为一个可选功能的缓存表不存在，连诊断命令都起不来。
    """

    def __init__(self, *, settings: Any = None, engine: Any = None) -> None:
        self._settings = settings
        self._engine = engine
        self._warned: set[str] = set()

    # -- 内部 --------------------------------------------------------------

    def _get_engine(self):
        if self._engine is None:
            from app.db import get_engine

            self._engine = get_engine(self._settings)
        return self._engine

    def _note(self, where: str, exc: BaseException) -> None:
        """存储失败只警告一次（避免每次调用刷屏），业务照常继续。"""
        if where in self._warned:
            return
        self._warned.add(where)
        logger.warning(
            f"[大模型] {where}失败，本次降级为「无缓存/无审计」继续运行："
            f"{type(exc).__name__}: {exc}"
        )

    # -- LLMStore ----------------------------------------------------------

    def get_cached(self, cache_key: str) -> CacheEntry | None:
        from sqlalchemy import text

        from app.db import fetch_one

        try:
            row = fetch_one(
                text(
                    """
                    SELECT response_text, tokens_in, tokens_out, cost_cny, model
                    FROM llm_cache WHERE cache_key = :key
                    """
                ),
                {"key": cache_key},
                engine=self._get_engine(),
            )
        except Exception as exc:  # noqa: BLE001 - 存储不可用不能影响业务
            self._note("读缓存", exc)
            return None
        if not row:
            return None

        try:  # 命中次数是统计信息，写失败不影响本次使用
            from sqlalchemy import text as _text

            with self._get_engine().begin() as conn:
                conn.execute(
                    _text("UPDATE llm_cache SET hit_count = hit_count + 1 WHERE cache_key = :key"),
                    {"key": cache_key},
                )
        except Exception as exc:  # noqa: BLE001
            self._note("更新缓存命中次数", exc)

        return CacheEntry(
            text=str(row["response_text"]),
            tokens_in=int(row["tokens_in"] or 0),
            tokens_out=int(row["tokens_out"] or 0),
            cost_cny=float(row["cost_cny"] or 0.0),
            model=str(row["model"] or ""),
        )

    def put_cached(
        self,
        cache_key: str,
        *,
        task: str,
        provider: str,
        model: str,
        prompt_version: str,
        request_json: str,
        entry: CacheEntry,
    ) -> None:
        from app.db import upsert
        from app.models import llm_cache

        row = {
            "cache_key": cache_key,
            "task": task,
            "provider": provider,
            "model": model,
            "prompt_version": prompt_version,
            "request_json": request_json,
            "response_text": entry.text,
            "tokens_in": entry.tokens_in,
            "tokens_out": entry.tokens_out,
            "cost_cny": entry.cost_cny,
        }
        try:
            upsert(
                llm_cache,
                [row],
                ["cache_key"],
                do_nothing=True,  # 只写一次：第一次的响应被冻结
                engine=self._get_engine(),
            )
        except Exception as exc:  # noqa: BLE001
            self._note("写缓存", exc)

    def log_call(self, record: CallRecord) -> None:
        from sqlalchemy import insert

        from app.models import llm_call

        row = {
            "task": record.task,
            "trade_date": record.trade_date,
            "provider": record.provider,
            "model": record.model,
            "prompt_version": record.prompt_version,
            "input_hash": record.input_hash,
            "cache_hit": record.cache_hit,
            "ok": record.ok,
            "fallback": record.fallback,
            "error": record.error or None,
            "tokens_in": record.tokens_in,
            "tokens_out": record.tokens_out,
            "cost_cny": record.cost_cny,
            "latency_ms": record.latency_ms,
        }
        try:
            with self._get_engine().begin() as conn:
                conn.execute(insert(llm_call).values(**row))
        except Exception as exc:  # noqa: BLE001
            self._note("写审计", exc)

    def cost_on(self, day: date) -> float:
        from sqlalchemy import text

        from app.db import fetch_scalar

        start = datetime.combine(day, dt_time.min)
        end = start + timedelta(days=1)
        try:
            value = fetch_scalar(
                text(
                    """
                    SELECT COALESCE(SUM(cost_cny), 0) FROM llm_call
                    WHERE called_at >= :start AND called_at < :end
                    """
                ),
                {"start": start, "end": end},
                engine=self._get_engine(),
            )
        except Exception as exc:  # noqa: BLE001
            self._note("统计当日成本", exc)
            return 0.0
        return float(value or 0.0)

    # -- 统计（afc llm stats 用）------------------------------------------

    def summary(self, days: int = 7) -> list[dict[str, Any]]:
        """按任务聚合最近 N 天：调用数 / 缓存命中 / 降级数 / 成本。"""
        from sqlalchemy import text

        from app.db import fetch_all

        since = datetime.now() - timedelta(days=max(1, int(days)))
        rows = fetch_all(
            text(
                """
                SELECT task,
                       COUNT(*)                                          AS calls,
                       SUM(CASE WHEN cache_hit THEN 1 ELSE 0 END)        AS cache_hits,
                       SUM(CASE WHEN fallback  THEN 1 ELSE 0 END)        AS fallbacks,
                       ROUND(SUM(cost_cny), 6)                           AS cost_cny,
                       MAX(called_at)                                    AS last_called_at
                FROM llm_call
                WHERE called_at >= :since
                GROUP BY task
                ORDER BY calls DESC, task
                """
            ),
            {"since": since},
            engine=self._get_engine(),
        )
        return [
            {
                "task": row["task"],
                "calls": int(row["calls"] or 0),
                "cache_hits": int(row["cache_hits"] or 0),
                "fallbacks": int(row["fallbacks"] or 0),
                "cost_cny": float(row["cost_cny"] or 0.0),
                "last_called_at": row["last_called_at"],
            }
            for row in rows
        ]

    def cache_size(self) -> int:
        from sqlalchemy import text

        from app.db import fetch_scalar

        value = fetch_scalar(text("SELECT COUNT(*) FROM llm_cache"), engine=self._get_engine())
        return int(value or 0)


__all__ = ["LLMStore", "MemoryLLMStore", "DbLLMStore"]
