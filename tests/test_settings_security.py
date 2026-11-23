"""设置接口的密钥打码与「重查询已拆出」回归测试。

两个真实问题（2026-11-16）
--------------------------
1. `/api/settings` 把整份 `data_sources`（含同花顺 `api_key: sk-fuyao-…`）
   原样返回浏览器。前端只用 priority / interval / retries，**从不使用密钥**，
   这条数据没有任何用途，只是多了一个泄露面（页面脚本 / 扩展 / 调试面板）。
2. 同一个接口里还塞了 `quality`（扫描 90 天，约 1.8 秒）与 `deepen`
   （统计全表，约 2.1 秒），导致每次进设置页首屏白等 4.4 秒——即使你只想看自选池。
   现在两者按 Tab 懒加载（`/api/quality`、`/api/deepen/status`）。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.config import AppSettings
from app.web.api_evidence import _mask_secrets


def test_mask_secrets_keeps_last_four_only() -> None:
    masked = _mask_secrets(
        {
            "priority": ["baostock"],
            "hithink": {"api_key": "sk-fuyao-abcdef1234", "base_url": "https://x"},
            "nested": [{"token": "token-value-9999"}, {"note": "不是密钥"}],
        }
    )

    assert masked["priority"] == ["baostock"]
    assert masked["hithink"]["api_key"] == "****1234"
    assert masked["hithink"]["base_url"] == "https://x"
    assert masked["nested"][0]["token"] == "****9999"
    assert masked["nested"][1]["note"] == "不是密钥"


def test_mask_secrets_leaves_empty_key_empty() -> None:
    """没配密钥时保持空串：前端据此显示「未配置」，而不是一把假密钥。"""
    assert _mask_secrets({"api_key": ""})["api_key"] == ""
    assert _mask_secrets({"api_key": "   "})["api_key"] == "   "


def test_short_secret_keeps_no_tail() -> None:
    """8 位的密钥露尾 4 位等于露一半，短值一律只显示 ****。"""
    assert _mask_secrets({"token": "abcd1234"})["token"] == "****"
    assert _mask_secrets({"token": "abcdefghijkl"})["token"] == "****ijkl"


def test_build_registry_never_logs_credential_values(monkeypatch) -> None:
    """误传整个 settings 时，日志只许出现类型名，绝不 repr 出口令/密钥。

    真实事故（2026-11-17）：`build_registry(settings)` 把 settings 当成
    源名 iterable 遍历，元素是 `('database', DatabaseSettings(...password=...))`，
    而 warning 用 `{name!r}` 直接打印 —— 数据库口令与 api_key 整条进日志。
    """
    from app.data.sources import base

    logged: list[str] = []
    monkeypatch.setattr(base.logger, "warning", lambda msg, *a, **k: logged.append(str(msg)))
    monkeypatch.setattr("app.utils.netguard.install_network_guard", lambda *a, **k: None)

    secret = "super-secret-password-9999"
    payload = [
        ("database", {"password": secret, "host": "127.0.0.1"}),
        ("data_sources", {"api_key": "sk-live-abcdef1234"}),
        "baostock",
    ]
    registry = base.build_registry(payload)

    assert [s.name for s in registry.sources] == ["baostock"], "合法源名仍要生效"
    joined = "\n".join(logged)
    assert secret not in joined, "口令绝不能进日志"
    assert "sk-live-abcdef1234" not in joined, "api_key 绝不能进日志"
    assert "password" not in joined
    assert "dict" in joined or "tuple" in joined, "应只报类型名，便于定位误传"


class _FakeCalendar:
    source = "test"
    min_date = date(2020, 1, 1)
    max_date = date(2026, 12, 31)

    def __len__(self) -> int:
        return 10


def test_settings_never_returns_raw_api_key(monkeypatch, settings: AppSettings) -> None:
    from fastapi.testclient import TestClient

    from app.web.app import create_app

    settings.data_sources.hithink.api_key = "sk-fuyao-secret-7788"
    app = create_app(settings)
    monkeypatch.setattr("app.analysis.load_positions", lambda *_a, **_k: [])
    monkeypatch.setattr("app.analysis.rebalance_summary", lambda *_a, **_k: {})
    monkeypatch.setattr("app.data.calendar.get_calendar", lambda *_a, **_k: _FakeCalendar())
    monkeypatch.setattr("app.web.routes._load_sync_states", lambda *_a, **_k: [])

    response = TestClient(app).get("/api/settings")

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert "sk-fuyao-secret-7788" not in response.text
    assert body["data_sources"]["hithink"]["api_key"] == "****7788"
    # 重查询已拆出：首屏不再带 quality / deepen
    assert "quality" not in body
    assert "deepen" not in body
    assert "targets" in body and "sync_states" in body


def test_quality_endpoint_is_independent(monkeypatch) -> None:
    """quality 仍能单独提供（设置页 Tab 懒加载用），且默认只看 90 天。"""
    from fastapi.testclient import TestClient

    from app.web.app import create_app

    seen: dict[str, Any] = {}
    app = create_app(AppSettings())
    monkeypatch.setattr(
        "app.db.check_data_quality",
        lambda *a, **k: seen.update(k) or {"行情概览": {"total": 1}, "是否健康": True},
    )

    response = TestClient(app).get("/api/quality")

    assert response.status_code == 200
    assert response.json()["是否健康"] is True
    assert seen.get("recent_days") == 90


def test_series_metrics_unchanged_for_zero_dividends() -> None:
    """双口径重构不能悄悄改掉原口径（sim/metrics 与 prices.compute_metrics 同源）。"""
    import pandas as pd

    curve = pd.DataFrame(
        {"trade_date": pd.date_range("2026-01-05", periods=5, freq="B"), "equity": [100, 102, 101, 104, 103]}
    )
    from app.sim.metrics import compute_metrics as sim_metrics

    result = sim_metrics(account_id="T", strategy="s", equity_curve=curve, initial_cash=100.0)

    assert result.total_return == pytest.approx(0.03)
    assert result.unit_nav is None  # 没给分红序列 → 不提供单位净值口径
