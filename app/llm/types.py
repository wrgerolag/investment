"""大模型证据层的公共类型与异常契约（docs/LLM_PRD.md §3.1）。

失败分两类，处理方式**必须不同**
--------------------------------
* **业务不可用**（未启用、无密钥、超预算、超时、坏 JSON、校验不通过）
  → 网关返回 `LLMResult(fallback=True)`，调用方用规则值继续。**绝不抛到业务层。**
* **完整性被破坏**（回放模式下缓存缺失）
  → 抛 `LLMReplayMiss`，让回测立刻失败。

为什么这条区分如此重要：静默降级在**生产**是宽容，在**回测**是造假。
回测里少了几天的模型输出却照常出收益曲线，比直接报错危险得多。

本模块只放**纯数据与纯函数**（哈希、成本估算、JSON 解析），不碰网络与数据库。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class LLMError(RuntimeError):
    """大模型层失败的基类：网关会把它转成 `fallback`，不向上抛。"""


class LLMRetriableError(LLMError):
    """可重试失败：网络中断、超时、HTTP 429、HTTP 5xx。

    由网关按指数退避重试；仍失败则降级。
    """


class LLMReplayMiss(LLMError):
    """回放模式下缓存缺失（**完整性被破坏**，必须让调用方失败）。

    这只会在 `llm.replay=true` 时出现。看到它说明：要么抽取任务还没跑，
    要么提示词版本/模型换了却没重新抽取——两种都必须先补数据，不能继续回测。
    """


# ---------------------------------------------------------------------------
# 请求 / 响应 / 结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LLMRequest:
    """一次模型调用的全部输入（不可变，便于日志与复现）。"""

    task: str
    model: str
    system: str
    user: str
    temperature: float = 0.0
    max_tokens: int = 1024
    timeout_seconds: float = 30.0
    expects_json: bool = True


@dataclass(frozen=True)
class LLMResponse:
    """提供方返回的原始结果（已提取正文与 usage）。"""

    text: str
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0
    model: str = ""


@dataclass(frozen=True)
class LLMResult:
    """网关对业务层暴露的唯一结果对象。

    调用约定（很重要）::

        result = gateway.complete(task, payload)
        value = result.payload if result.ok else rule_value

    `ok=False` 一定有 `error` 说明原因，且**一定**已经写进审计表
    （`enabled=false` 除外：那是默认状态，记了会污染降级率统计）。
    """

    task: str
    text: str = ""
    payload: Any | None = None
    cached: bool = False
    fallback: bool = False
    error: str = ""
    model: str = ""
    prompt_version: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    cost_cny: float = 0.0
    latency_ms: int = 0

    @property
    def ok(self) -> bool:
        """是否拿到了可用结果（缓存命中也算可用）。"""
        return not self.fallback


@dataclass(frozen=True)
class CacheEntry:
    """缓存里的一条响应。"""

    text: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_cny: float = 0.0
    model: str = ""


@dataclass(frozen=True)
class CallRecord:
    """一条审计记录（对应 `llm_call` 表的一行）。"""

    task: str
    provider: str
    model: str
    prompt_version: str
    input_hash: str
    cache_hit: bool = False
    ok: bool = True
    fallback: bool = False
    error: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    cost_cny: float = 0.0
    latency_ms: int = 0
    trade_date: date | None = None
    called_at: datetime = field(default_factory=datetime.now)


# ---------------------------------------------------------------------------
# 纯函数（可单独单测，不需要网关）
# ---------------------------------------------------------------------------


def sha256_hex(text: str) -> str:
    """UTF-8 文本的 sha256（64 位十六进制）。"""
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def make_cache_key(
    *,
    task: str,
    model: str,
    prompt_version: str,
    user_prompt: str,
    system: str = "",
    extras: str = "",
) -> str:
    """内容寻址缓存键：任务 + 模型 + 提示词版本 + system + 输入 + 额外请求字段。

    提示词版本与模型名都进键，所以下面两件事在**结构上**不可能发生：
    * 改了提示词却读回旧答案；
    * 换了模型却复用旧答案。

    `system` 也进键：万一改 system 却忘了升版本号，缓存会自然失效而不是静默复用。
    `extras` 是 `llm.extra_body` 的稳定序列化（如 DeepSeek 的 thinking 开关）：
    它同样影响输出，同样必须进键——否则"关掉思考模式"后还会读回旧答案。
    """
    material = "\x1e".join((task, model, prompt_version, system, user_prompt, extras))
    return sha256_hex(material)


def estimate_cost(
    tokens_in: int,
    tokens_out: int,
    *,
    price_in_per_1k_cny: float,
    price_out_per_1k_cny: float,
) -> float:
    """按配置单价估算成本（元），保留 6 位小数。

    这是**自我约束**用的估算值，不是对账依据：真实账单以供应商为准。
    """
    cost = (
        max(0, int(tokens_in)) / 1000.0 * max(0.0, float(price_in_per_1k_cny))
        + max(0, int(tokens_out)) / 1000.0 * max(0.0, float(price_out_per_1k_cny))
    )
    return round(cost, 6)


_FENCE = re.compile(r"```(?:json)?\s*(.+?)\s*```", re.S)


def parse_json_payload(text: str) -> Any:
    """从模型输出里解析 JSON，容忍 ```json 围栏与前后多余文字。

    为什么要容忍：不同的 OpenAI 兼容端点对 `response_format` 的支持不一致，
    有的会在 JSON 外面套一层说明。**宽容解析 + 严格校验**比"要求模型完美"更可靠。

    Raises:
        LLMError: 完全解析不出 JSON。
    """
    raw = str(text or "").strip()
    if not raw:
        raise LLMError("模型返回空内容")

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    fenced = _FENCE.search(raw)
    if fenced:
        try:
            return json.loads(fenced.group(1))
        except json.JSONDecodeError:
            pass

    starts = [pos for pos in (raw.find("{"), raw.find("[")) if pos >= 0]
    if starts:
        start = min(starts)
        end = max(raw.rfind("}"), raw.rfind("]"))
        if end > start:
            try:
                return json.loads(raw[start : end + 1])
            except json.JSONDecodeError:
                pass

    raise LLMError(f"返回内容不是合法 JSON：{raw[:120]}")


def truncate(text: str, limit: int = 500) -> str:
    """截断文本（审计表里 error 列是 VARCHAR(500)）。"""
    value = str(text or "")
    return value if len(value) <= limit else value[: limit - 1] + "…"


def mask_secret(value: str, *, keep: int = 4) -> str:
    """把密钥打成掩码（`sk-****abcd`），用于 `afc llm doctor` 输出。

    规则：长度 <= keep*2 时全遮；否则保留头尾各 keep 位。
    任何日志/终端输出都**不得**出现明文密钥。
    """
    text = str(value or "")
    if not text:
        return "（未配置）"
    if len(text) <= keep * 2:
        return "*" * len(text)
    return f"{text[:keep]}****{text[-keep:]}"


__all__ = [
    "LLMError",
    "LLMRetriableError",
    "LLMReplayMiss",
    "LLMRequest",
    "LLMResponse",
    "LLMResult",
    "CacheEntry",
    "CallRecord",
    "sha256_hex",
    "make_cache_key",
    "estimate_cost",
    "parse_json_payload",
    "truncate",
    "mask_secret",
]
