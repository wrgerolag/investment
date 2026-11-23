"""大模型网关：全系统**唯一**的模型调用入口（docs/LLM_PRD.md FR-2 / FR-9）。

调用顺序（每一步的失败行为都是写明的，不是"看情况"）
----------------------------------------------------
1. 任务必须在注册表里 → 否则抛 `ValueError`（编码错误，越早炸越好）
2. `enabled=false` → 直接 fallback，**不建连接、不读密钥、不发请求**
3. 渲染提示词 → 算缓存键（任务+模型+提示词版本+system+输入）
4. 缓存命中 → 直接返回（`cached=True`）——这是回放模式唯一允许的路径
5. `replay=true` 且未命中 → **抛 `LLMReplayMiss`**（完整性被破坏，不许静默降级）
6. 日预算超限 → fallback + 审计
7. 调提供方（可重试错误按指数退避重试）
8. JSON 解析 + schema 校验 → 失败则 fallback，**不写缓存**（避免污染）
9. 写缓存 + 写审计 → 返回

一条容易写错的会计规则
----------------------
缓存命中时：`LLMResult.cost_cny` 显示**这条响应当初的成本**（参考信息），
但写进 `llm_call` 的 `cost_cny` 是 **0**——今天没有为它花钱。
预算核算只看后者，否则缓存命中会被重复计费。
"""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from datetime import date
from typing import Any

from loguru import logger

from app.config import AppSettings
from app.llm.peak import describe as describe_peak
from app.llm.peak import is_peak
from app.llm.prompts import PromptSpec, get_prompt
from app.llm.providers import BaseProvider, build_provider
from app.llm.store import DbLLMStore, LLMStore
from app.llm.types import (
    CacheEntry,
    CallRecord,
    LLMError,
    LLMReplayMiss,
    LLMRequest,
    LLMResponse,
    LLMResult,
    LLMRetriableError,
    estimate_cost,
    make_cache_key,
    parse_json_payload,
    sha256_hex,
    truncate,
)
from app.utils.retry import retry_call


def _stable_extras(extra: Mapping[str, Any] | None) -> str:
    """把 `extra_body` 序列化成稳定的字符串（进缓存键）。

    `sort_keys=True`：字典顺序不同不该产生两个缓存键。
    """
    if not extra:
        return ""
    return json.dumps(dict(extra), ensure_ascii=False, sort_keys=True)


class LLMGateway:
    """带缓存/审计/预算/回放保护的大模型调用入口。

    Args:
        settings: 应用配置（读取 `settings.llm`）。
        provider: 覆盖默认提供方（测试注入假实现用）。
        store: 覆盖默认存储（测试用 `MemoryLLMStore`）。
        retry_base_delay: 重试基础间隔（秒）；测试可设为 0 以免拖慢用例。
    """

    def __init__(
        self,
        settings: AppSettings,
        *,
        provider: BaseProvider | None = None,
        store: LLMStore | None = None,
        retry_base_delay: float = 0.8,
    ) -> None:
        self.settings = settings
        self.cfg = settings.llm
        self.provider = provider if provider is not None else build_provider(self.cfg)
        self.store: LLMStore = store if store is not None else DbLLMStore(settings=settings)
        self.retry_base_delay = max(0.0, float(retry_base_delay))
        #: 进程内累计花费（数据库不可用时的兜底预算保护）
        self._session_spend: dict[date, float] = {}
        #: 调度器是多线程的，花费累加必须加锁（少记一次就等于多花一次）
        self._spend_lock = threading.Lock()

    # -- 对外属性 ----------------------------------------------------------

    @property
    def available(self) -> bool:
        """是否具备调用条件（配置打开 + 有提供方）。密钥问题由提供方在调用时报告。"""
        return bool(self.cfg.enabled and self.provider is not None)

    @property
    def provider_name(self) -> str:
        return str(getattr(self.provider, "name", "none"))

    # -- 主入口 ------------------------------------------------------------

    def complete(
        self,
        task: str,
        payload: Mapping[str, Any] | None = None,
        *,
        trade_date: date | None = None,
    ) -> LLMResult:
        """执行一次任务。

        Returns:
            `LLMResult`。`ok=False` 时调用方应使用规则值——**不要重试、不要猜**。

        Raises:
            ValueError: 任务未注册或提示词模板缺字段（编码错误）。
            LLMReplayMiss: 回放模式下缓存缺失（完整性被破坏）。
        """
        spec = get_prompt(task)
        data = dict(payload or {})
        model, temperature, max_tokens = self._effective(spec, task)
        day = trade_date or date.today()

        # 1) 未启用：默认状态，不建连接、不记审计（记了会污染降级率统计）
        if not self.cfg.enabled:
            return LLMResult(
                task=task,
                model=model,
                prompt_version=spec.version,
                fallback=True,
                error="llm.enabled=false（未启用，使用规则值）",
            )

        # 2) 没有可用提供方
        if self.provider is None:
            return self._give_up(task, spec, model, day, "provider 不可用（llm.provider=none 或未知值）")

        user_prompt = spec.render(data)  # 缺字段 → ValueError，属于编码错误
        input_hash = sha256_hex(user_prompt)
        cache_key = make_cache_key(
            task=task,
            model=model,
            prompt_version=spec.version,
            user_prompt=user_prompt,
            system=spec.system,
            extras=_stable_extras(self.cfg.extra_body),
        )
        use_cache = bool(self.cfg.cache_enabled and spec.cacheable)

        # 3) 缓存命中（回放模式唯一允许的路径）
        if use_cache:
            entry = self.store.get_cached(cache_key)
            if entry is not None:
                try:
                    decoded = self._decode(spec, entry.text)
                except (LLMError, ValueError) as exc:
                    logger.warning(f"[大模型] 缓存内容不可用，按未命中处理：{exc}")
                else:
                    self._record(
                        task=task, spec=spec, model=model, input_hash=input_hash, day=day,
                        cache_hit=True, ok=True, fallback=False, error="",
                        tokens_in=entry.tokens_in, tokens_out=entry.tokens_out,
                        cost=0.0, latency=0,
                    )
                    return LLMResult(
                        task=task, text=entry.text, payload=decoded, cached=True,
                        model=model, prompt_version=spec.version,
                        tokens_in=entry.tokens_in, tokens_out=entry.tokens_out,
                        cost_cny=entry.cost_cny,
                    )

        # 4) 回放模式缺缓存：这是完整性故障，必须让回测失败
        if self.cfg.replay:
            raise LLMReplayMiss(
                f"回放模式下任务 {task}@{spec.version} 的缓存缺失（key={cache_key[:12]}…）。"
                "请先用同一模型、同一提示词版本跑一次抽取，再回放。"
            )

        # 5) 谷时限制：高峰时段不调用（缓存命中已在上一步返回，不产生费用）
        if self.cfg.off_peak_only and not spec.allow_peak and is_peak(self.settings):
            return self._give_up(
                task, spec, model, day,
                f"peak_hours：当前是高峰时段（{describe_peak(self.settings)}），"
                "配置为只在谷时调用",
                input_hash=input_hash,
                quiet=True,
            )

        # 6) 日预算
        spent = self._spent_today(day)
        cap = float(self.cfg.daily_cost_cap_cny)
        if cap > 0 and spent >= cap:
            return self._give_up(
                task, spec, model, day,
                f"daily_cost_cap：今日已用约 {spent:.4f} 元 ≥ 上限 {cap:.2f} 元",
                input_hash=input_hash,
            )

        # 6) 真正调用（只有可重试错误才重试）
        request = LLMRequest(
            task=task,
            model=model,
            system=spec.system,
            user=user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=float(self.cfg.timeout_seconds),
            expects_json=spec.expects_json,
        )
        try:
            response = retry_call(
                self._invoke,
                request,
                max_retries=int(self.cfg.max_retries),
                base_delay=self.retry_base_delay,
                max_delay=8.0,
                limiter=None,  # 模型端点与行情数据源不是一回事，不共享限流节奏
                retry_on=(LLMRetriableError,),
                swallow=(),
                what=f"大模型任务 {task}",
            )
        except LLMError as exc:
            return self._give_up(
                task, spec, model, day, f"{type(exc).__name__}: {exc}", input_hash=input_hash
            )
        except Exception as exc:  # noqa: BLE001 - 旁路保护：任何异常都不许穿透到业务
            logger.warning(f"[大模型] 任务 {task} 发生未预期异常，降级为规则实现：{type(exc).__name__}: {exc}")
            return self._give_up(
                task, spec, model, day, f"{type(exc).__name__}: {exc}", input_hash=input_hash
            )

        cost = self._cost(response)
        with self._spend_lock:
            self._session_spend[day] = round(self._session_spend.get(day, 0.0) + cost, 6)

        # 7) 解析与校验：失败**不写缓存**（坏响应不该被冻结进历史）
        try:
            decoded = self._decode(spec, response.text)
        except (LLMError, ValueError) as exc:
            return self._give_up(
                task, spec, model, day, f"schema：{type(exc).__name__}: {exc}",
                tokens_in=response.tokens_in, tokens_out=response.tokens_out,
                cost=cost, latency=response.latency_ms, input_hash=input_hash,
            )

        # 8) 写缓存（同一 key 只写一次，响应被冻结）
        if use_cache:
            self.store.put_cached(
                cache_key,
                task=task,
                provider=self.provider_name,
                model=model,
                prompt_version=spec.version,
                request_json=user_prompt,
                entry=CacheEntry(
                    text=response.text,
                    tokens_in=response.tokens_in,
                    tokens_out=response.tokens_out,
                    cost_cny=cost,
                    model=response.model or model,
                ),
            )

        self._record(
            task=task, spec=spec, model=model, input_hash=input_hash, day=day,
            cache_hit=False, ok=True, fallback=False, error="",
            tokens_in=response.tokens_in, tokens_out=response.tokens_out,
            cost=cost, latency=response.latency_ms,
        )
        return LLMResult(
            task=task,
            text=response.text,
            payload=decoded,
            model=response.model or model,
            prompt_version=spec.version,
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
            cost_cny=cost,
            latency_ms=response.latency_ms,
        )

    # -- 内部 --------------------------------------------------------------

    def _invoke(self, request: LLMRequest) -> LLMResponse:
        if self.provider is None:  # 理论上不会到这里
            raise LLMError("没有可用的提供方")
        return self.provider.complete(request)

    def _effective(self, spec: PromptSpec, task: str) -> tuple[str, float, int]:
        """任务级配置 > 提示词规格 > 全局配置。"""
        task_cfg = self.cfg.tasks.get(task)
        model = (task_cfg.model if task_cfg and task_cfg.model else self.cfg.model) or ""

        temperature = float(self.cfg.temperature)
        if spec.temperature is not None:
            temperature = float(spec.temperature)
        if task_cfg is not None and task_cfg.temperature is not None:
            temperature = float(task_cfg.temperature)

        max_tokens = int(self.cfg.max_tokens)
        if spec.max_tokens is not None:
            max_tokens = int(spec.max_tokens)
        if task_cfg is not None and task_cfg.max_tokens is not None:
            max_tokens = int(task_cfg.max_tokens)
        return model, temperature, max_tokens

    @staticmethod
    def _decode(spec: PromptSpec, text: str) -> Any:
        """解析并按需校验；不通过就抛异常（由调用方决定是降级还是失败）。"""
        if not spec.expects_json:
            return None
        parsed = parse_json_payload(text)
        if spec.validator is not None:
            spec.validator(parsed)
        return parsed

    def _cost(self, response: LLMResponse) -> float:
        return estimate_cost(
            response.tokens_in,
            response.tokens_out,
            price_in_per_1k_cny=float(self.cfg.price_in_per_1k_cny),
            price_out_per_1k_cny=float(self.cfg.price_out_per_1k_cny),
        )

    def _spent_today(self, day: date) -> float:
        """今日花费 = max(数据库累计, 本进程累计)。

        max 是安全的：两个数都是真实花费的**子集**，取大不会高估，
        只会在数据库不可用时仍保留最低限度的预算保护。
        """
        try:
            stored = float(self.store.cost_on(day))
        except Exception as exc:  # noqa: BLE001 - 存储层通常已兜底，这里再兜一次
            logger.warning(f"[大模型] 读取当日花费失败（按 0 处理）：{exc}")
            stored = 0.0
        with self._spend_lock:
            session = self._session_spend.get(day, 0.0)
        return max(stored, session)

    def _give_up(
        self,
        task: str,
        spec: PromptSpec,
        model: str,
        day: date,
        error: str,
        *,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost: float = 0.0,
        latency: int = 0,
        input_hash: str = "",
        record: bool = True,
        quiet: bool = False,
    ) -> LLMResult:
        """降级：记审计、返回 fallback（**绝不抛异常**）。

        Args:
            quiet: True 时用 INFO 而不是 WARNING——谷时限制属于**预期行为**
                （配置就是要求它不调用），不该像故障一样刷警告。
        """
        message = truncate(error)
        if record:
            self._record(
                task=task, spec=spec, model=model, input_hash=input_hash, day=day,
                cache_hit=False, ok=False, fallback=True, error=message,
                tokens_in=tokens_in, tokens_out=tokens_out, cost=cost, latency=latency,
            )
            log = logger.info if quiet else logger.warning
            log(f"[大模型] 任务 {task} 降级为规则实现：{message}")
        return LLMResult(
            task=task,
            model=model,
            prompt_version=spec.version,
            fallback=True,
            error=message,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_cny=cost,
            latency_ms=latency,
        )

    def _record(
        self,
        *,
        task: str,
        spec: PromptSpec,
        model: str,
        input_hash: str,
        day: date,
        cache_hit: bool,
        ok: bool,
        fallback: bool,
        error: str,
        tokens_in: int,
        tokens_out: int,
        cost: float,
        latency: int,
    ) -> None:
        """写审计。存储层自身会吞掉数据库异常，这里再兜一层防止自定义存储抛错。"""
        record = CallRecord(
            task=task,
            provider=self.provider_name,
            model=model,
            prompt_version=spec.version,
            input_hash=input_hash,
            cache_hit=cache_hit,
            ok=ok,
            fallback=fallback,
            error=truncate(error),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_cny=cost,
            latency_ms=latency,
            trade_date=day,
        )
        try:
            self.store.log_call(record)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[大模型] 写审计失败（不影响业务）：{type(exc).__name__}: {exc}")


__all__ = ["LLMGateway"]
