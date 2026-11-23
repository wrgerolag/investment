"""提示词注册表（版本化）。

为什么版本号是**数据**而不是注释
--------------------------------
缓存键与审计表都包含 `prompt_version`。改了提示词却不升版本号，就会
"今天读回昨天的答案"，而这在日志里**完全看不出来**——缓存命中率不会异常，
成本不会异常，只有结论在悄悄变化。所以版本号必须是结构的一部分。

为什么任务必须注册
------------------
`get_prompt()` 找不到任务时抛 `ValueError`（而不是返回空提示词）。
让模型回答一个空问题，比直接报错危险得多：它会一本正经地编。

L0 只注册 `ping`（诊断探针）。`news_event` 等真实任务在 L1 随需求一起加入，
它们的提示词与 schema 已在 docs/LLM_PRD.md 附录 A 定稿。
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from loguru import logger


@dataclass(frozen=True)
class PromptSpec:
    """一个任务的完整提示词规格（不可变）。

    Attributes:
        name: 任务名（登记在 `PROMPTS` 里的 key）。
        version: 提示词版本；**改动提示词必须升版本**。
        system: system 消息。
        user_template: user 消息模板，用 `str.format` 填充。
        description: 中文说明（`afc llm doctor` 展示）。
        expects_json: 是否要求 JSON 输出（否则 `payload` 为 None）。
        cacheable: 是否允许缓存（探针类任务应设 False）。
        temperature / max_tokens: 覆盖全局配置（None 表示继承）。
        validator: 结构化校验；抛异常即视为模型失败（**不写缓存**）。
    """

    name: str
    version: str
    system: str
    user_template: str
    description: str = ""
    expects_json: bool = True
    cacheable: bool = True
    #: 是否允许在高峰时段调用（默认不允许）。
    #: 只有诊断探针这类**几乎不花钱**的任务才该打开；抽取类任务一律等谷时。
    allow_peak: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    validator: Callable[[Any], None] | None = None

    def render(self, payload: Mapping[str, Any]) -> str:
        """渲染 user 消息。

        Raises:
            ValueError: 模板里用到的字段在 payload 中不存在。
                这条错误会在**调用模型之前**发生——宁可在这里失败，
                也不要把 `{summary}` 原样发给模型。
        """
        try:
            return self.user_template.format(**dict(payload))
        except KeyError as exc:
            missing = exc.args[0] if exc.args else "?"
            raise ValueError(
                f"提示词 {self.name}@{self.version} 缺少字段 {missing!r}；"
                f"payload 现有字段：{sorted(payload)}"
            ) from exc


# ---------------------------------------------------------------------------
# 已注册任务
# ---------------------------------------------------------------------------

PING = PromptSpec(
    name="ping",
    version="v1",
    description="连通性探针：验证 base_url / 密钥 / 超时是否可用（真实调用，不写缓存）",
    system="你是连通性探针。只回复一个词：OK",
    user_template="请回复 OK。请求编号：{nonce}",
    expects_json=False,
    cacheable=False,
    allow_peak=True,  # 探针只花几十个 token，不必等到谷时
    max_tokens=16,
)

#: 任务名 -> 规格（L1 起会加入 news_event 等）
PROMPTS: dict[str, PromptSpec] = {PING.name: PING}

#: 实现了具体任务的模块：导入它们 = 调用 register_prompt()
#:
#: 为什么用**延迟导入**而不是在文件顶部 import：
#: 任务模块（app.data.news_event）自己要用 `PromptSpec`/`register_prompt`，
#: 顶部互相 import 会成环。延迟到「第一次查任务」时再加载，既没有环，
#: 又保证 `afc llm doctor` 不用先手动 import 就能列出全部任务。
_TASK_MODULES: tuple[str, ...] = ("app.data.news_event", "app.llm.narrative")

_TASKS_LOADED = False


def register_prompt(spec: PromptSpec) -> None:
    """登记一个任务（任务模块在自己的模块级调用）。"""
    existing = PROMPTS.get(spec.name)
    if existing is not None and existing.version != spec.version:
        logger.warning(
            f"[大模型] 任务 {spec.name} 的提示词版本被替换："
            f"{existing.version} -> {spec.version}（缓存键与审计都会跟着变）"
        )
    PROMPTS[spec.name] = spec


def _ensure_task_modules_loaded() -> None:
    """导入任务模块，让它们把自己注册进来。

    失败只记警告：一个任务模块坏了，不应该让 `afc llm doctor` 起不来。
    """
    global _TASKS_LOADED
    if _TASKS_LOADED:
        return
    _TASKS_LOADED = True  # 先置位，避免循环导入时无限递归
    for module_name in _TASK_MODULES:
        try:
            importlib.import_module(module_name)
        except Exception as exc:  # noqa: BLE001 - 诊断命令不得因任务模块坏了而崩溃
            logger.warning(f"[大模型] 加载任务模块 {module_name} 失败（该任务不可用）：{exc}")


def get_prompt(name: str) -> PromptSpec:
    """按任务名取提示词规格。

    Raises:
        ValueError: 任务未注册（这是编码/配置错误，不是运行期故障）。
    """
    _ensure_task_modules_loaded()
    try:
        return PROMPTS[name]
    except KeyError as exc:
        raise ValueError(f"未注册的大模型任务 {name!r}；已注册：{sorted(PROMPTS)}") from exc


def describe_prompts() -> list[dict[str, Any]]:
    """列出已注册任务（`afc llm doctor` 用）。"""
    _ensure_task_modules_loaded()
    return [
        {
            "name": spec.name,
            "version": spec.version,
            "description": spec.description,
            "expects_json": spec.expects_json,
            "cacheable": spec.cacheable,
        }
        for spec in sorted(PROMPTS.values(), key=lambda item: item.name)
    ]


__all__ = [
    "PromptSpec",
    "PROMPTS",
    "PING",
    "get_prompt",
    "register_prompt",
    "describe_prompts",
]
