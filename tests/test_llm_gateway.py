"""大模型证据层的离线测试（不联网、不连库）。

覆盖的是**契约**，不是实现细节：
* 默认关闭时，一次网络请求都不发；
* 缓存命中时，第二次真的不再调用（且审计里标了 cache_hit）；
* 回放模式缺缓存必须**抛错**，不能静默降级；
* 模型挂掉/返回垃圾 → 业务降级，但**钱已经花了要记账**；
* 坏响应**不许写进缓存**（否则回放会读到一份错的"历史"）。
"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from app.config import AppSettings, LLMSettings
from app.llm import (
    PROMPTS,
    CacheEntry,
    LLMError,
    LLMGateway,
    LLMReplayMiss,
    LLMRetriableError,
    MemoryLLMStore,
    OpenAICompatibleProvider,
    PromptSpec,
    estimate_cost,
    make_cache_key,
    mask_secret,
    parse_json_payload,
)
from app.llm.providers import BaseProvider
from app.llm.types import CallRecord, LLMRequest, LLMResponse

# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FakeProvider(BaseProvider):
    """可编程的假提供方：记录调用次数，可返回正文或抛异常。"""

    name = "fake"

    def __init__(self, text: str = '{"value": 1}', error: BaseException | None = None) -> None:
        self.text = text
        self.error = error
        self.calls = 0
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return LLMResponse(
            text=self.text,
            tokens_in=1000,
            tokens_out=500,
            latency_ms=7,
            model=request.model,
        )


def _settings(*, enabled: bool = True, **llm_kwargs: object) -> AppSettings:
    """构造测试配置（不读 config.yaml，不受本机配置影响）。"""
    values: dict[str, object] = {
        "enabled": enabled,
        "base_url": "http://127.0.0.1:9/v1",
        "model": "test-model",
        "daily_cost_cap_cny": 5.0,
        "price_in_per_1k_cny": 0.001,
        "price_out_per_1k_cny": 0.002,
        "max_retries": 0,
    }
    values.update(llm_kwargs)
    return AppSettings(llm=LLMSettings(**values))  # type: ignore[arg-type]


def _register(
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str = "test_echo",
    version: str = "v1",
    cacheable: bool = True,
    validator=None,
) -> PromptSpec:
    """往注册表里塞一个临时任务（monkeypatch 会在用例结束时还原）。"""
    spec = PromptSpec(
        name=name,
        version=version,
        system="你是测试用抽取器。只输出 JSON。",
        user_template="请处理：{text}",
        description="测试任务",
        cacheable=cacheable,
        validator=validator,
    )
    monkeypatch.setitem(PROMPTS, name, spec)
    return spec


def _require_value(payload: object) -> None:
    if not isinstance(payload, dict) or "value" not in payload:
        raise ValueError("缺少 value 字段")


# ---------------------------------------------------------------------------
# 可关闭性：默认不发任何请求
# ---------------------------------------------------------------------------


def test_llm_disabled_by_default() -> None:
    """默认关闭：这是"引入大模型不改变任何现有行为"的前提。"""
    cfg = LLMSettings()
    assert cfg.enabled is False
    assert cfg.replay is False
    assert cfg.model == "deepseek-chat"


def test_disabled_returns_fallback_without_calling_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch)
    provider = FakeProvider()
    gateway = LLMGateway(_settings(enabled=False), provider=provider, store=MemoryLLMStore())

    result = gateway.complete("test_echo", {"text": "hi"})

    assert result.fallback is True
    assert result.ok is False
    assert "enabled=false" in result.error
    assert provider.calls == 0


def test_provider_none_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch)
    gateway = LLMGateway(_settings(provider="none"), store=MemoryLLMStore())

    result = gateway.complete("test_echo", {"text": "hi"})

    assert result.fallback is True
    assert "provider" in result.error


# ---------------------------------------------------------------------------
# 缓存：命中即不再调用，且冻结第一次的响应
# ---------------------------------------------------------------------------


def test_cache_hit_avoids_second_call_and_is_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch, validator=_require_value)
    provider = FakeProvider()
    store = MemoryLLMStore()
    gateway = LLMGateway(_settings(), provider=provider, store=store)

    first = gateway.complete("test_echo", {"text": "hello"})
    second = gateway.complete("test_echo", {"text": "hello"})

    assert first.ok is True
    assert first.payload == {"value": 1}
    assert first.cached is False
    assert second.ok is True
    assert second.cached is True
    assert provider.calls == 1

    calls = store.calls
    assert [record.cache_hit for record in calls] == [False, True]
    # 缓存命中那次**不计费**：今天没有为它花钱（展示的是历史成本，写进审计的是 0）
    assert calls[1].cost_cny == 0.0
    assert calls[0].cost_cny > 0


def test_cache_key_scoped_by_prompt_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """改了提示词版本 = 换了一个任务，不可能读回旧答案。"""
    provider = FakeProvider()
    store = MemoryLLMStore()

    _register(monkeypatch, version="v1")
    LLMGateway(_settings(), provider=provider, store=store).complete("test_echo", {"text": "x"})

    _register(monkeypatch, version="v2")
    LLMGateway(_settings(), provider=provider, store=store).complete("test_echo", {"text": "x"})

    assert provider.calls == 2


def test_non_cacheable_task_always_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch, name="test_probe", cacheable=False)
    provider = FakeProvider()
    store = MemoryLLMStore()
    gateway = LLMGateway(_settings(), provider=provider, store=store)

    gateway.complete("test_probe", {"text": "x"})
    gateway.complete("test_probe", {"text": "x"})

    assert provider.calls == 2
    assert store.cache == {}


def test_cache_freezes_first_response() -> None:
    """同一 key 只写一次：即使模型后来给出不同答案，回放也必须读到当时那个。"""
    store = MemoryLLMStore()
    for text in ("first", "second"):
        store.put_cached(
            "k",
            task="t",
            provider="p",
            model="m",
            prompt_version="v1",
            request_json="r",
            entry=CacheEntry(text=text),
        )

    entry = store.get_cached("k")
    assert entry is not None
    assert entry.text == "first"


def test_cache_key_includes_model_version_system_and_payload() -> None:
    base = {"task": "t", "model": "m", "prompt_version": "v1", "user_prompt": "u", "system": "s"}
    key = make_cache_key(**base)

    assert len(key) == 64
    assert key == make_cache_key(**base)
    assert key != make_cache_key(**{**base, "prompt_version": "v2"})
    assert key != make_cache_key(**{**base, "model": "m2"})
    assert key != make_cache_key(**{**base, "user_prompt": "u2"})
    assert key != make_cache_key(**{**base, "system": "s2"})


# ---------------------------------------------------------------------------
# 回放：只读缓存，缺了必须炸
# ---------------------------------------------------------------------------


def test_replay_miss_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch)
    provider = FakeProvider()
    gateway = LLMGateway(_settings(replay=True), provider=provider, store=MemoryLLMStore())

    with pytest.raises(LLMReplayMiss):
        gateway.complete("test_echo", {"text": "never-seen"})

    assert provider.calls == 0


def test_replay_serves_cache_without_calling_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch)
    store = MemoryLLMStore()
    LLMGateway(_settings(), provider=FakeProvider(), store=store).complete("test_echo", {"text": "warm"})

    replay_provider = FakeProvider()
    result = LLMGateway(_settings(replay=True), provider=replay_provider, store=store).complete(
        "test_echo", {"text": "warm"}
    )

    assert result.ok is True
    assert result.cached is True
    assert replay_provider.calls == 0


# ---------------------------------------------------------------------------
# 降级：模型挂掉不影响业务，但钱要记账
# ---------------------------------------------------------------------------


def test_provider_failure_degrades_and_is_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch)
    provider = FakeProvider(error=LLMRetriableError("boom"))
    store = MemoryLLMStore()
    gateway = LLMGateway(_settings(max_retries=1), provider=provider, store=store, retry_base_delay=0)

    result = gateway.complete("test_echo", {"text": "x"})

    assert result.fallback is True
    assert "boom" in result.error
    assert provider.calls == 2  # 首次 + 1 次重试
    assert store.calls[-1].fallback is True
    assert store.calls[-1].ok is False


def test_non_retriable_error_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch)
    provider = FakeProvider(error=LLMError("HTTP 401：密钥无效"))
    gateway = LLMGateway(_settings(max_retries=3), provider=provider, store=MemoryLLMStore(), retry_base_delay=0)

    result = gateway.complete("test_echo", {"text": "x"})

    assert result.fallback is True
    assert provider.calls == 1  # 401 重试也没用


def test_invalid_json_degrades_and_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch)
    store = MemoryLLMStore()
    gateway = LLMGateway(_settings(), provider=FakeProvider(text="抱歉，我不能回答"), store=store)

    result = gateway.complete("test_echo", {"text": "x"})

    assert result.fallback is True
    assert "JSON" in result.error
    assert store.cache == {}  # 坏响应不许冻结进历史
    assert store.calls[-1].cost_cny > 0  # 但钱已经花了，必须记账


def test_schema_rejection_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch, validator=_require_value)
    store = MemoryLLMStore()
    gateway = LLMGateway(_settings(), provider=FakeProvider(text='{"other": 2}'), store=store)

    result = gateway.complete("test_echo", {"text": "x"})

    assert result.fallback is True
    assert "schema" in result.error
    assert store.cache == {}


# ---------------------------------------------------------------------------
# 预算
# ---------------------------------------------------------------------------


def test_budget_cap_blocks_call(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch)
    provider = FakeProvider()
    store = MemoryLLMStore()
    store.log_call(
        CallRecord(
            task="test_echo",
            provider="fake",
            model="test-model",
            prompt_version="v1",
            input_hash="h",
            cost_cny=10.0,
        )
    )
    gateway = LLMGateway(_settings(daily_cost_cap_cny=5.0), provider=provider, store=store)

    result = gateway.complete("test_echo", {"text": "x"})

    assert result.fallback is True
    assert "daily_cost_cap" in result.error
    assert provider.calls == 0


def test_cost_estimation() -> None:
    assert estimate_cost(1000, 500, price_in_per_1k_cny=0.001, price_out_per_1k_cny=0.002) == pytest.approx(
        0.002
    )
    assert estimate_cost(0, 0, price_in_per_1k_cny=1.0, price_out_per_1k_cny=1.0) == 0.0


# ---------------------------------------------------------------------------
# 纯函数与配置安全
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1}',
        '```json\n{"a": 1}\n```',
        '好的，结果如下：\n{"a": 1}\n以上。',
    ],
)
def test_parse_json_tolerates_wrappers(text: str) -> None:
    assert parse_json_payload(text) == {"a": 1}


def test_parse_json_rejects_garbage() -> None:
    with pytest.raises(LLMError):
        parse_json_payload("我不懂你在说什么")


def test_prompt_render_missing_field_raises() -> None:
    spec = PromptSpec(name="t", version="v1", system="s", user_template="需要 {summary}")
    with pytest.raises(ValueError, match="summary"):
        spec.render({"title": "x"})


def test_unregistered_task_raises() -> None:
    with pytest.raises(ValueError, match="未注册"):
        LLMGateway(_settings(), provider=FakeProvider(), store=MemoryLLMStore()).complete("nope", {})


def test_api_key_is_secret_and_masked() -> None:
    cfg = LLMSettings(enabled=True, api_key="sk-secret-value-1234")

    assert cfg.api_key_value == "sk-secret-value-1234"
    assert cfg.has_api_key is True
    assert "sk-secret-value" not in str(cfg.api_key)  # SecretStr 的 repr 是 **********
    assert "sk-secret-value" not in repr(cfg)


def test_mask_secret_never_returns_plaintext() -> None:
    masked = mask_secret("sk-1234567890abcd")
    assert "1234567890" not in masked
    assert masked.endswith("abcd")
    assert mask_secret("") == "（未配置）"
    assert mask_secret("short") == "*" * 5


# ---------------------------------------------------------------------------
# HTTP 层：请求形状、错误分类、JSON 模式降级
#
# 这一段不联网：把 urllib.request.urlopen 换成一个可编程的假实现，
# 验证的是"我们发出去什么"和"我们怎么理解回来的东西"。
# ---------------------------------------------------------------------------


class _FakeHTTPResponse:
    """满足 `with urlopen(...) as resp: resp.read()` 的最小假响应。"""

    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _http_error(code: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://x/v1/chat/completions", code, "err", {}, io.BytesIO(body.encode()))


def _request() -> LLMRequest:
    return LLMRequest(task="t", model="m", system="s", user="u", timeout_seconds=1.0)


def test_provider_sends_expected_request_and_parses_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_urlopen(request, timeout=None):  # noqa: ANN001, ARG001
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["headers"] = dict(request.header_items())
        return _FakeHTTPResponse(
            {
                "model": "m-2026",
                "choices": [{"message": {"content": '{"a": 1}'}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            }
        )

    monkeypatch.setattr("app.llm.providers.urllib.request.urlopen", fake_urlopen)
    provider = OpenAICompatibleProvider(base_url="http://x/v1/", api_key="k")

    response = provider.complete(_request())

    assert response.text == '{"a": 1}'
    assert (response.tokens_in, response.tokens_out) == (12, 3)
    assert response.model == "m-2026"
    assert captured["url"] == "http://x/v1/chat/completions"
    body = captured["body"]
    assert body["model"] == "m"
    assert body["messages"][0] == {"role": "system", "content": "s"}
    assert body["response_format"] == {"type": "json_object"}
    assert captured["headers"]["Authorization"] == "Bearer k"


def test_provider_401_is_not_retriable(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request, timeout=None):  # noqa: ANN001, ARG001
        raise _http_error(401, "invalid api key")

    monkeypatch.setattr("app.llm.providers.urllib.request.urlopen", fake_urlopen)
    provider = OpenAICompatibleProvider(base_url="http://x/v1", api_key="bad")

    with pytest.raises(LLMError) as info:
        provider.complete(_request())

    assert not isinstance(info.value, LLMRetriableError)  # 401 重试没有意义
    assert "401" in str(info.value)


def test_provider_500_is_retriable(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request, timeout=None):  # noqa: ANN001, ARG001
        raise _http_error(503, "upstream busy")

    monkeypatch.setattr("app.llm.providers.urllib.request.urlopen", fake_urlopen)

    with pytest.raises(LLMRetriableError):
        OpenAICompatibleProvider(base_url="http://x/v1", api_key="k").complete(_request())


def test_provider_downgrades_json_mode_on_400(monkeypatch: pytest.MonkeyPatch) -> None:
    """端点不支持 response_format 时，自动去掉该字段重试一次，而不是让用户去猜。"""
    bodies: list[dict] = []

    def fake_urlopen(request, timeout=None):  # noqa: ANN001, ARG001
        body = json.loads(request.data.decode("utf-8"))
        bodies.append(body)
        if "response_format" in body:
            raise _http_error(400, '{"error": "response_format is not supported"}')
        return _FakeHTTPResponse({"choices": [{"message": {"content": "OK"}}]})

    monkeypatch.setattr("app.llm.providers.urllib.request.urlopen", fake_urlopen)
    provider = OpenAICompatibleProvider(base_url="http://x/v1", api_key="k")

    response = provider.complete(_request())

    assert response.text == "OK"
    assert len(bodies) == 2
    assert "response_format" in bodies[0]
    assert "response_format" not in bodies[1]


def test_provider_without_key_fails_fast() -> None:
    provider = OpenAICompatibleProvider(base_url="http://x/v1", api_key="")

    with pytest.raises(LLMError, match="AFC_LLM__API_KEY"):
        provider.complete(_request())


def test_provider_merges_extra_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """DeepSeek 关思考模式靠 extra_body；必须真的进请求体。"""
    captured: dict[str, object] = {}

    def fake_urlopen(request, timeout=None):  # noqa: ANN001, ARG001
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeHTTPResponse({"choices": [{"message": {"content": "OK"}}]})

    monkeypatch.setattr("app.llm.providers.urllib.request.urlopen", fake_urlopen)
    provider = OpenAICompatibleProvider(
        base_url="http://x/v1",
        api_key="k",
        extra_body={"thinking": {"type": "disabled"}},
    )
    provider.complete(_request())

    body = captured["body"]
    assert body["thinking"] == {"type": "disabled"}
    assert body["model"] == "m"  # 扩展字段不能覆盖标准字段
    assert body["messages"][0]["role"] == "system"


def test_cache_key_scoped_by_extra_body() -> None:
    base = {"task": "t", "model": "m", "prompt_version": "v1", "user_prompt": "u"}

    assert make_cache_key(**base) != make_cache_key(**base, extras='{"thinking": {"type": "disabled"}}')
