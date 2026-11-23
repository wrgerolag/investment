"""大模型证据层（可选、默认关闭；docs/LLM_PRD.md）。

这一层只做两件事：**把文本变成结构化事实**、**把结构化事实变成人话**。
它不参与选股、不参与择时、不参与仓位——更不在任何成交路径上。

对外入口只有一个：`LLMGateway`。业务代码永远不要直接实例化问提供方，
否则缓存、审计、预算、回放保护会同时失效。

快速使用::

    from app.llm import LLMGateway

    gateway = LLMGateway(settings)
    result = gateway.complete("ping", {"nonce": "..."})
    if result.ok:
        ...  # 用 result.payload
    else:
        ...  # 用规则值——result.error 说明了原因
"""

from app.llm.gateway import LLMGateway
from app.llm.prompts import PING, PROMPTS, PromptSpec, describe_prompts, get_prompt, register_prompt
from app.llm.providers import BaseProvider, OpenAICompatibleProvider, build_provider
from app.llm.store import DbLLMStore, LLMStore, MemoryLLMStore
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
    mask_secret,
    parse_json_payload,
    sha256_hex,
    truncate,
)

__all__ = [
    "LLMGateway",
    "PromptSpec",
    "PROMPTS",
    "PING",
    "get_prompt",
    "describe_prompts",
    "register_prompt",
    "BaseProvider",
    "OpenAICompatibleProvider",
    "build_provider",
    "LLMStore",
    "MemoryLLMStore",
    "DbLLMStore",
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
