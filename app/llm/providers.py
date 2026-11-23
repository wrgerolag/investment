"""大模型提供方：只实现 OpenAI 兼容的 `POST /chat/completions`。

为什么用标准库 urllib 而不是 requests/httpx
-------------------------------------------
本项目刻意不引入重型依赖（更没有 langchain 这类框架）：
一个 POST 加一次 JSON 解析就够了，多一个依赖就多一份升级与供应链风险。
代价是要自己区分"可重试"与"不可重试"的错误——这正是本模块存在的意义：

===========================  ==========================================  ==========
情况                         行为                                       可重试
===========================  ==========================================  ==========
连接失败 / 超时 / 429 / 5xx   抛 `LLMRetriableError`                      ✅
其他 4xx（401/403/404/400）   抛 `LLMError`（密钥/模型名/路径写错了）        ❌
响应不是 JSON                 抛 `LLMError`                               ❌
choices 为空 / 正文为空        抛 `LLMError`                               ❌
===========================  ==========================================  ==========

`response_format={"type": "json_object"}` 不是所有端点都支持（尤其本地 vLLM/Ollama）。
遇到 400 且响应里提到 response_format 时，会**自动去掉该字段重试一次**，
而不是让用户去猜是哪家实现不合规。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any

from loguru import logger

from app.config import LLMSettings
from app.llm.types import LLMError, LLMRequest, LLMResponse, LLMRetriableError


class BaseProvider(ABC):
    """提供方接口：实现一个方法即可接入（测试里用假实现）。"""

    name: str = "base"

    @abstractmethod
    def complete(self, request: LLMRequest) -> LLMResponse:
        """执行一次调用。

        Raises:
            LLMRetriableError: 网络/限流/5xx 等可重试失败。
            LLMError: 其他不可重试失败（含未配置密钥）。
        """


class _JsonModeUnsupported(LLMError):
    """端点不接受 `response_format`（内部信号，不泄漏到网关之外）。"""


def _error_body(exc: urllib.error.HTTPError) -> str:
    """读 HTTP 错误响应体（截断），避免把整页 HTML 塞进日志。"""
    try:
        raw = exc.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - 读不出来就算了
        raw = ""
    text = " ".join(raw.split())
    return text[:200] if text else f"HTTP {exc.code}"


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class OpenAICompatibleProvider(BaseProvider):
    """任何 OpenAI 兼容端点：DeepSeek / Qwen / vLLM / Ollama…"""

    name = "openai_compatible"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        use_json_mode: bool = True,
        extra_body: Mapping[str, Any] | None = None,
    ) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.api_key = str(api_key or "")
        self.use_json_mode = bool(use_json_mode)
        #: 原样并入请求体（如 DeepSeek 的 `{"thinking": {"type": "disabled"}}`）。
        #: 只放**自定义扩展字段**：标准字段仍由 `_body()` 生成，避免把 messages 之类覆盖掉。
        self.extra_body = dict(extra_body or {})

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _body(self, request: LLMRequest, *, json_mode: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ],
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "stream": False,
        }
        if json_mode and request.expects_json:
            body["response_format"] = {"type": "json_object"}
        if self.extra_body:
            body.update(self.extra_body)
        return body

    def _post(self, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(  # noqa: S310 - 地址来自本地配置，不是外部输入
            self.endpoint,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {self.api_key}",
                "User-Agent": "ashare-fund-copilot/llm",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = _error_body(exc)
            if exc.code == 400 and "response_format" in detail and "response_format" in body:
                raise _JsonModeUnsupported(detail) from exc
            if exc.code == 429 or 500 <= exc.code < 600:
                raise LLMRetriableError(f"HTTP {exc.code}：{detail}") from exc
            raise LLMError(f"HTTP {exc.code}：{detail}") from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise LLMRetriableError(f"网络失败：{type(exc).__name__}: {exc}") from exc

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMError(f"响应不是 JSON：{raw[:120]}") from exc
        if not isinstance(data, dict):
            raise LLMError(f"响应结构异常（顶层不是对象）：{str(data)[:120]}")
        return data

    def complete(self, request: LLMRequest) -> LLMResponse:
        if not self.api_key:
            raise LLMError(
                "未配置密钥：请在 .env 里设置 AFC_LLM__API_KEY"
                "（不要写进 config.yaml——它会跟着配置一起被备份/泄露）"
            )

        json_mode = self.use_json_mode and request.expects_json
        started = time.monotonic()
        try:
            data = self._post(self._body(request, json_mode=json_mode), request.timeout_seconds)
        except _JsonModeUnsupported as exc:
            logger.warning(f"[大模型] 端点不支持 response_format，改为纯提示词约束重试：{exc}")
            data = self._post(self._body(request, json_mode=False), request.timeout_seconds)
        latency_ms = int((time.monotonic() - started) * 1000)
        return _to_response(data, request, latency_ms)


def _to_response(data: dict[str, Any], request: LLMRequest, latency_ms: int) -> LLMResponse:
    """从 chat/completions 响应里取正文与 usage。"""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMError(f"响应缺少 choices：{str(data)[:160]}")
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = message.get("content")
    if isinstance(content, list):  # 少数网关把正文分段返回
        content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    text = str(content or "").strip()
    if not text:
        raise LLMError("模型返回空内容")

    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    return LLMResponse(
        text=text,
        tokens_in=_as_int(usage.get("prompt_tokens") or usage.get("input_tokens")),
        tokens_out=_as_int(usage.get("completion_tokens") or usage.get("output_tokens")),
        latency_ms=latency_ms,
        model=str(data.get("model") or request.model),
    )


def build_provider(cfg: LLMSettings) -> BaseProvider | None:
    """按配置构造提供方；未启用或 provider=none 时返回 None（调用即降级）。"""
    if not cfg.enabled or cfg.provider == "none":
        return None
    if cfg.provider == "openai_compatible":
        return OpenAICompatibleProvider(
            base_url=cfg.base_url,
            api_key=cfg.api_key_value,
            use_json_mode=cfg.use_json_mode,
            extra_body=cfg.extra_body,
        )
    logger.warning(f"[大模型] 未知 provider={cfg.provider!r}，大模型层将直接降级为规则实现")
    return None


__all__ = ["BaseProvider", "OpenAICompatibleProvider", "build_provider"]
