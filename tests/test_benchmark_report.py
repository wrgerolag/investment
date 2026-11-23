"""日报里的「公开战法基准（B1）」段必须显式披露，不许静默省略。

三条底线：
1. 「今日要点」仍是第一个小节（它是给只想看结论的人写的，被挤到后面等于没有）；
2. 基准盘缺失时写明"缺失 + 怎么生成"，而不是装作没这回事；
3. 跑输了就把「未跑赢」这句话印在日报上——只写在准入报告里等于对日常使用者隐瞒。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app.analysis import render_report_markdown
from app.schemas import DailyReport

DAY = date(2026, 11, 23)
SECTION = "## 公开战法基准（B1）"


def _block(**overrides: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "available": True,
        "reason": "",
        "mode": "close",
        "window": ["2020-01-02", "2024-12-31"],
        "pool_size": 7,
        "project_sharpe": -0.218,
        "delta": -0.201,
        "underperforms": True,
        "verdict": "本项目被验证参数中位夏普 -0.218 vs 基准中位 -0.017（差 -0.201）→ **未跑赢公开战法基准**",
        "n_rows": 33,
        "typical": {"annual_return": 0.009, "max_drawdown": -0.3283, "sharpe": -0.017, "n_rows": 33},
        "per_strategy": [
            {
                "key": "dual-ma-20-60",
                "label": "双均线 20/60",
                "annual_return": 0.0008,
                "max_drawdown": -0.3342,
                "sharpe": -0.017,
                "n_codes": 7,
            },
            {
                "key": "buy-and-hold",
                "label": "买入持有（分母）",
                "annual_return": 0.0307,
                "max_drawdown": -0.418,
                "sharpe": 0.154,
                "n_codes": 7,
            },
        ],
    }
    block.update(overrides)
    return block


def _headings(body: str) -> list[str]:
    return [line for line in body.splitlines() if line.startswith(("# ", "## "))]


def test_baseline_section_comes_after_the_narrative() -> None:
    """今日要点第一，基准盘第二：结论先读，基准靠后但不缺席。"""
    body = render_report_markdown(
        DailyReport(trade_date=DAY, baseline=_block()),
        narrative_md="## 今日要点（机器叙述）\n\n温度 41.5。\n",
    )

    headings = _headings(body)
    assert headings[0].startswith("# 每日投资报告")
    assert headings[1].startswith("## 今日要点")
    assert headings[2] == SECTION


def test_baseline_section_renders_table_and_verdict() -> None:
    body = render_report_markdown(DailyReport(trade_date=DAY, baseline=_block()))

    start = body.index(SECTION)
    section = body[start:]
    assert "2020-01-02 ~ 2024-12-31" in section
    assert "**不含 HOLDOUT**" in section
    assert "| 战法 | 年化 | 最大回撤 | 夏普 |" in section
    assert "| 双均线 20/60 | +0.08% | -33.42% | -0.017 |" in section
    assert "| **池内战法中位数** | +0.90% | -32.83% | -0.017（33 条明细） |" in section
    assert "未跑赢公开战法基准" in section


def test_baseline_missing_is_stated_not_silently_omitted() -> None:
    body = render_report_markdown(DailyReport(trade_date=DAY, baseline=None))

    assert SECTION in body
    section = body[body.index(SECTION) :]
    assert "基准盘不可用" in section
    assert "python scripts/baseline_panel.py" in section


def test_baseline_unavailable_prints_the_reason() -> None:
    block = _block(available=False, reason="基准盘里没有 next_open 口径（可用：close）")
    body = render_report_markdown(DailyReport(trade_date=DAY, baseline=block))

    section = body[body.index(SECTION) :]
    assert "基准盘里没有 next_open 口径" in section
    assert "| 战法 |" not in section


def test_missing_numbers_render_as_dash_not_zero() -> None:
    """缺失值必须写「—」：把缺失画成 0.000 会被误读成"跑平了"。"""
    block = _block(
        per_strategy=[
            {
                "key": "grid-5pct",
                "label": "网格 5%",
                "annual_return": None,
                "max_drawdown": None,
                "sharpe": None,
                "n_codes": 0,
            }
        ],
        typical={},
    )
    body = render_report_markdown(DailyReport(trade_date=DAY, baseline=block))

    section = body[body.index(SECTION) :]
    assert "| 网格 5% | — | — | — |" in section
    assert "池内战法中位数" not in section
