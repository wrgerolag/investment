"""谷时（空闲时段）判断与网关拦截的测试。

价格差一倍，所以这里的边界必须是**精确**的：
09:00 算高峰、12:00 不算；周末与节假日全天算谷时。
写错一个边界，要么白等半天，要么多花一倍钱。
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from app.config import AppSettings, LLMSettings
from app.llm import LLMResult, MemoryLLMStore
from app.llm import peak as pk
from app.llm.prompts import PROMPTS, PromptSpec


def _settings(**kwargs) -> AppSettings:
    values = {"enabled": True, "base_url": "http://127.0.0.1:9/v1", "model": "test-model"}
    values.update(kwargs)
    return AppSettings(llm=LLMSettings(**values))


class FakeProvider:
    name = "fake"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, request):  # noqa: ANN001, ARG002
        self.calls += 1
        from app.llm.types import LLMResponse

        return LLMResponse(text='{"value": 1}', tokens_in=10, tokens_out=5)


# ---------------------------------------------------------------------------
# 窗口解析
# ---------------------------------------------------------------------------


def test_parse_windows() -> None:
    windows = pk.parse_windows(["09:00-12:00", "14:00-18:00"])

    assert len(windows) == 2
    assert windows[0][0].strftime("%H:%M") == "09:00"
    assert windows[1][1].strftime("%H:%M") == "18:00"


@pytest.mark.parametrize("raw", [["09:00"], ["12:00-09:00"], ["9-17"], ["25:00-26:00"]])
def test_parse_windows_rejects_bad_format(raw: list[str]) -> None:
    with pytest.raises(ValueError):
        pk.parse_windows(raw)


def test_config_validator_rejects_bad_window() -> None:
    with pytest.raises(ValueError):
        LLMSettings(peak_windows=["09:00"])


# ---------------------------------------------------------------------------
# 高峰判断（边界精确）
# ---------------------------------------------------------------------------


@pytest.fixture
def trading_day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pk, "is_trading_day", lambda day: True)


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        ("08:59", False),
        ("09:00", True),  # 左闭
        ("11:59", True),
        ("12:00", False),  # 右开
        ("13:59", False),
        ("14:00", True),
        ("17:59", True),
        ("18:00", False),
        ("21:00", False),
    ],
)
def test_peak_boundaries_on_trading_day(trading_day, moment: str, expected: bool) -> None:
    now = datetime.strptime(f"2026-10-20 {moment}", "%Y-%m-%d %H:%M")

    assert pk.is_peak(_settings(), now) is expected


def test_weekend_is_off_peak_all_day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pk, "is_trading_day", lambda day: False)
    now = datetime(2026, 10, 24, 10, 0)  # 周六 10:00

    assert pk.is_peak(_settings(), now) is False


def test_unknown_calendar_is_treated_as_trading_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """读不到日历 -> 保守按交易日处理（宁可多等，也不多花钱）。"""
    monkeypatch.setattr(pk, "is_trading_day", lambda day: None)

    assert pk.is_peak(_settings(), datetime(2026, 10, 20, 10, 0)) is True
    assert pk.is_peak(_settings(), datetime(2026, 10, 20, 20, 0)) is False


def test_empty_windows_means_no_restriction() -> None:
    assert pk.is_peak(_settings(peak_windows=[]), datetime(2026, 10, 20, 10, 0)) is False


def test_current_window_end(trading_day) -> None:
    end = pk.current_window_end(_settings(), datetime(2026, 10, 20, 10, 30))

    assert end is not None
    assert end.strftime("%H:%M") == "12:00"
    assert pk.current_window_end(_settings(), datetime(2026, 10, 20, 20, 0)) is None


def test_describe_mentions_the_state(trading_day) -> None:
    assert "高峰" in pk.describe(_settings(), datetime(2026, 10, 20, 10, 0))
    assert "谷时" in pk.describe(_settings(), datetime(2026, 10, 20, 20, 0))


# ---------------------------------------------------------------------------
# 网关拦截
# ---------------------------------------------------------------------------


class FakeGatewayStore(MemoryLLMStore):
    pass


def _register(monkeypatch: pytest.MonkeyPatch, name: str = "test_peak") -> PromptSpec:
    spec = PromptSpec(
        name=name,
        version="v1",
        system="s",
        user_template="说 {text}",
        validator=lambda payload: None,
    )
    monkeypatch.setitem(PROMPTS, name, spec)
    return spec


def test_gateway_refuses_in_peak(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.llm.gateway import LLMGateway

    _register(monkeypatch)
    monkeypatch.setattr("app.llm.gateway.is_peak", lambda settings, now=None: True)
    monkeypatch.setattr("app.llm.gateway.describe_peak", lambda settings, now=None: "高峰（09:00-12:00）")
    provider = FakeProvider()
    store = FakeGatewayStore()
    settings = _settings(off_peak_only=True)

    result = LLMGateway(settings, provider=provider, store=store).complete("test_peak", {"text": "x"})

    assert result.fallback is True
    assert "peak_hours" in result.error
    assert provider.calls == 0
    # 仍然留痕：事后能看出"不是模型坏了，是时段问题"
    assert store.calls and store.calls[-1].fallback is True


def test_gateway_calls_off_peak(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.llm.gateway import LLMGateway

    _register(monkeypatch)
    monkeypatch.setattr("app.llm.gateway.is_peak", lambda settings, now=None: False)
    provider = FakeProvider()
    settings = _settings(off_peak_only=True)

    result = LLMGateway(settings, provider=provider, store=FakeGatewayStore()).complete(
        "test_peak", {"text": "x"}
    )

    assert result.ok is True
    assert provider.calls == 1


def test_probe_is_allowed_in_peak(monkeypatch: pytest.MonkeyPatch) -> None:
    """ping 只花几十 token，没必要让它等到晚上。"""
    from app.llm.gateway import LLMGateway

    monkeypatch.setattr("app.llm.gateway.is_peak", lambda settings, now=None: True)
    provider = FakeProvider()
    settings = _settings(off_peak_only=True)
    # ping 不写缓存，FakeProvider 返回的是 JSON 文本，但 ping 不解析 JSON
    result = LLMGateway(settings, provider=provider, store=FakeGatewayStore()).complete(
        "ping", {"nonce": "n"}
    )

    assert result.ok is True
    assert provider.calls == 1


def test_off_peak_flag_off_means_normal_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.llm.gateway import LLMGateway

    _register(monkeypatch)
    monkeypatch.setattr("app.llm.gateway.is_peak", lambda settings, now=None: True)
    provider = FakeProvider()

    result = LLMGateway(_settings(off_peak_only=False), provider=provider, store=FakeGatewayStore()).complete(
        "test_peak", {"text": "x"}
    )

    assert result.ok is True
    assert provider.calls == 1


def test_event_extraction_is_skipped_unless_auto_extract_is_on() -> None:
    """因子已判定 fail，默认不再让定时任务自动花钱。"""
    from app.scheduler.jobs import job_event_extraction

    settings = _settings(auto_extract=False)

    result = job_event_extraction(settings)

    assert result is not None
    assert result["状态"] == "已跳过"
    assert "auto_extract" in str(result["原因"])


def test_llm_result_fallback_is_not_confused_with_error() -> None:
    result = LLMResult(task="t", fallback=True, error="peak_hours")
    assert result.ok is False
    assert isinstance(date.today(), date)
