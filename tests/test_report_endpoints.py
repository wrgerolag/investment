"""日报 / 数据质量接口的序列化回归测试。

真实故障（2026-11-16）
----------------------
`app/web/routes.py` 里两处写的是::

    return JSONResponse(payload, default=str)

Starlette 的 `JSONResponse` **没有** `default` 参数，这一行在序列化之前就抛
`TypeError`，于是：

    GET /api/reports/2026-11-16 -> 500
    GET /api/quality            -> 500

前后端各自看起来都"有实现"，但页面上永远只看到"加载失败"。这类错误
不会在 import 时暴露（只在请求时炸），所以必须用接口测试盯住。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.config import AppSettings


def test_json_helper_serializes_dates_and_decimal() -> None:
    from app.web.routes import _json

    response = _json(
        {
            "trade_date": date(2026, 11, 16),
            "created_at": datetime(2026, 11, 16, 23, 1, 3),
            "amount": Decimal("1234.56"),
            "标题": "中文不应被转义成 \\uXXXX",
        }
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "2026-11-16" in body
    assert "1234.56" in body
    assert "中文不应被转义" in body
    assert response.media_type == "application/json"


@pytest.fixture
def client(settings: AppSettings):
    from fastapi.testclient import TestClient

    from app.web.app import create_app

    # 不进入上下文管理器 = 不触发 lifespan（不启动调度器、不跑开机补全）
    return TestClient(create_app(settings))


def test_report_by_date_endpoint_returns_json(monkeypatch, client) -> None:
    payload: dict[str, Any] = {
        "trade_date": date(2026, 11, 16),
        "content_md": "# 日报",
        "created_at": datetime(2026, 11, 16, 23, 1, 3),
    }
    monkeypatch.setattr("app.analysis.load_report", lambda settings, target: payload)

    response = client.get("/api/reports/2026-11-16")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["trade_date"] == "2026-11-16"
    assert body["content_md"] == "# 日报"


def test_report_by_date_missing_is_404(monkeypatch, client) -> None:
    monkeypatch.setattr("app.analysis.load_report", lambda settings, target: None)

    response = client.get("/api/reports/2020-01-02")

    assert response.status_code == 404


def test_quality_endpoint_defaults_to_recent_window(monkeypatch, client) -> None:
    """默认必须带 `recent_days`：全量扫描 870 万行会 60 秒不返回（接口挂死）。"""
    seen: dict[str, Any] = {}

    def fake_quality(*args, **kwargs):
        seen.update(kwargs)
        return {"checked_at": datetime(2026, 11, 16, 23, 0, 0), "issues": []}

    monkeypatch.setattr("app.db.check_data_quality", fake_quality)

    response = client.get("/api/quality")

    assert response.status_code == 200, response.text
    assert seen.get("recent_days") == 90
    assert response.json()["issues"] == []


def test_quality_endpoint_clamps_window(monkeypatch, client) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        "app.db.check_data_quality",
        lambda *a, **k: seen.update(k) or {"issues": []},
    )

    client.get("/api/quality?days=99999")

    assert seen.get("recent_days") == 3650


# ---------------------------------------------------------------------------
# P1：样本外检验结论端点（把已有的 p 值/verdict 摆到台面上）
# ---------------------------------------------------------------------------


def _wf_payload() -> dict[str, Any]:
    return {
        "generated_at": "2026-11-13",
        "window": ["2020-01-02", "2026-10-15"],
        "train_years": 3,
        "rule": "训练段总收益最大",
        "folds": [
            {
                "account": "A-trend-guard", "strategy": "trend-guard", "test_year": 2023,
                "test_window": ["2023-01-01", "2023-12-31"], "total_return": -0.05,
                "annual_return": -0.05, "max_drawdown": -0.06, "sharpe": -2.1, "trades": 8,
                "win_rate": 0.0, "profit_factor": 0.0, "t_stat": -1.5, "p_value": 0.93,
                "significant_at_5pct": False, "params": {"fast_window": 60}, "segment": "WF-2023",
            },
        ],
        "daily_returns": [0.0] * 3000,  # 大数组：不应被整包回传
        "oos_returns": [-0.05],
        "warnings": [{"type": "ineffective_param", "account": "C", "param": "top_n", "note": "x"}],
        "t_stat": -0.664, "p_value": 0.7465, "significant_at_5pct": False,
        "oos_mean_return": -0.0105,
        "verdict": "OOS 日收益均值未显著大于 0：没有证据支持正收益（样本量物理限制）",
    }


def _valid_payload() -> dict[str, Any]:
    return {
        "generated_at": "2026-11-13",
        "train_window": ["2020-01-02", "2022-12-31"],
        "valid_window": ["2023-01-02", "2026-10-15"],
        "selection": {"selected_on": "train"},
        "oos_eval_count": 3,
        "valid": [
            {"account": "A-trend-guard", "strategy": "trend-guard", "segment": "验证",
             "total_return": 0.0017, "max_drawdown": -0.1484, "sharpe": -0.251, "trades": 59,
             "win_rate": 0.5429, "profit_factor": 1.011, "t_stat": 0.079, "p_value": 0.4685,
             "significant_at_5pct": False},
        ],
        "full": [
            {"account": "A-trend-guard", "strategy": "trend-guard", "segment": "全区间",
             "total_return": -0.0288, "max_drawdown": -0.219, "sharpe": -0.243, "trades": 76,
             "win_rate": 0.4762, "profit_factor": 0.891, "t_stat": -0.022, "p_value": 0.5086,
             "significant_at_5pct": False},
        ],
        "warnings": [],
    }


def test_validation_endpoint_surfaces_oos_verdict(monkeypatch, client) -> None:
    """端点必须把 walk_forward 的 verdict/p 值/显著性如实呈现，且不回传日收益大数组。"""
    wf, valid = _wf_payload(), _valid_payload()
    monkeypatch.setattr(
        "app.web.api_pages._read_data_json",
        lambda name: wf if name == "walk_forward.json" else valid if name == "validation.json" else None,
    )

    response = client.get("/api/validation")

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["available"] is True
    assert data["generated_at"] == "2026-11-13"
    walk = data["walk_forward"]
    assert walk["verdict"] == wf["verdict"]
    assert walk["p_value"] == 0.7465
    assert walk["significant_at_5pct"] is False
    assert walk["oos_mean_return"] == -0.0105
    assert walk["fold_count"] == 1
    assert "daily_returns" not in walk, "上千个日收益浮点不应整包回传"
    assert "params" not in walk["folds"][0], "逐 fold 只保留表现键，丢掉 params"
    assert walk["folds"][0]["win_rate"] == 0.0
    assert data["holdout"]["valid"][0]["profit_factor"] == 1.011
    assert data["holdout"]["oos_eval_count"] == 3


def test_validation_endpoint_degrades_when_files_missing(monkeypatch, client) -> None:
    """产物缺失时诚实降级：available=False、对应段 None、notes 给出补跑命令，绝不 500。"""
    monkeypatch.setattr("app.web.api_pages._read_data_json", lambda name: None)

    response = client.get("/api/validation")

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["available"] is False
    assert data["walk_forward"] is None
    assert data["holdout"] is None
    assert len(data["notes"]) == 2
    assert any("validate_strategies.py" in n for n in data["notes"])
