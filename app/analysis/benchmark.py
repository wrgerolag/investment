"""公开战法基准盘（B1）的读取、对比与人类可读摘要。

基准盘由 ``scripts/baseline_panel.py`` 生成到 ``data/baseline_panel.json``；
「本项目被验证参数的夏普中位数」取自 ``data/validation.json`` 的 sensitivity
记录。两者都是**同口径冻结快照**：

- 每次打开日报都重跑 21 秒回测既不必要，也会让同一份结论随数据漂移而无法归因；
- 要更新基准盘，就显式执行 ``python scripts/baseline_panel.py``。

因此本模块**只读不跑**，并且缺失文件时返回 ``None`` 而不是抛错——基准盘
缺失不能让日报生成失败，但必须在日报里写明「缺失」，不许静默跳过。

数据来源纪律：基准盘区间固定在 TRAIN+DEV（止于 2024-12-31），**不触碰
HOLDOUT**；这里不做任何时间过滤，因为过滤逻辑属于生成侧。
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent

#: 基准盘快照（由 ``scripts/baseline_panel.py`` 生成）
DEFAULT_PANEL_PATH = ROOT / "data" / "baseline_panel.json"
#: 本项目参数验证结果（含 sensitivity 逐档夏普）
DEFAULT_VALIDATION_PATH = ROOT / "data" / "validation.json"

#: 支持的成交口径
MODES: tuple[str, ...] = ("close", "next_open")

MISSING_PANEL_HINT = (
    "基准盘缺失：先跑 `python scripts/baseline_panel.py`（B1 公开战法基准盘），"
    "否则无法判断本项目是否跑赢了「路人战法」。"
)

#: 低于该夏普差视为「与基准无实质差别」，用于措辞而不是判定
_EPS = 1e-9


def load_json(path: Path | str | None) -> dict[str, Any] | None:
    """读一个 JSON 文件；不存在或解析失败都返回 ``None``（不抛错）。"""
    target = Path(path) if path is not None else None
    if target is None or not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def load_panel(path: Path | str | None = None) -> dict[str, Any] | None:
    """读基准盘快照。"""
    return load_json(DEFAULT_PANEL_PATH if path is None else path)


def project_sharpe_median(
    validation: dict[str, Any] | None = None,
    *,
    path: Path | str | None = None,
) -> float | None:
    """本项目被验证参数的夏普中位数。

    Args:
        validation: 已读入的 ``data/validation.json``；None 时按 ``path`` 读取。
        path: 自定义 validation 路径（测试用），默认 ``data/validation.json``。

    取 ``sensitivity`` 记录的 ``sharpe`` 中位数——这是「本项目实际产出的
    参数档位」的典型水平，而不是精选后最好的那一档。
    """
    payload = validation if validation is not None else load_json(
        DEFAULT_VALIDATION_PATH if path is None else path
    )
    if not payload:
        return None
    records = payload.get("sensitivity") or []
    sharpes = [
        float(record["sharpe"])
        for record in records
        if isinstance(record, dict) and record.get("sharpe") is not None
    ]
    return statistics.median(sharpes) if sharpes else None


def _median_of(values: list[Any]) -> float | None:
    nums = [float(v) for v in values if isinstance(v, (int, float))]
    return statistics.median(nums) if nums else None


def compare(
    panel: dict[str, Any] | None = None,
    *,
    project_sharpe: float | None = None,
    mode: str = "close",
) -> dict[str, Any]:
    """把「本项目参数中位夏普」与「基准盘战法中位夏普」摆到一起。

    Returns:
        结构化结论（供日报 / 准入报告 / 页面共用同一口径）::

            {
              "available": bool,          # 基准盘是否可读且含该口径
              "reason": str | None,       # 不可用时的人话原因
              "mode": "close" | "next_open",
              "window": [start, end] | None,
              "pool_size": int | None,
              "typical": {...} | None,    # 池内战法中位数（不含买入持有）
              "n_rows": int | None,       # 中位数由多少条明细算出
              "per_strategy": [ {...}, ... ],
              "project_sharpe": float | None,
              "delta": float | None,      # 本项目 - 基准
              "underperforms": bool | None,  # True = 连路人战法都没跑赢
            }
    """
    empty: dict[str, Any] = {
        "available": False,
        "reason": None,
        "mode": mode,
        "window": None,
        "pool_size": None,
        "typical": None,
        "n_rows": None,
        "per_strategy": [],
        "project_sharpe": project_sharpe,
        "delta": None,
        "underperforms": None,
    }
    if not panel:
        empty["reason"] = MISSING_PANEL_HINT
        return empty

    summary = panel.get("summary") or {}
    block = summary.get(mode)
    if not isinstance(block, dict):
        available_modes = sorted(summary.keys())
        empty["reason"] = (
            f"基准盘没有 {mode} 口径；可用：{' / '.join(available_modes) or '（空）'}"
        )
        return empty

    per_strategy = block.get("per_strategy") or {}
    typical = block.get("typical") or None
    window = [panel.get("start"), panel.get("end")] if panel.get("start") else None
    pool = panel.get("pool") or []

    rows: list[dict[str, Any]] = []
    for key in per_strategy:
        item = per_strategy[key] or {}
        rows.append(
            {
                "key": key,
                "label": item.get("label") or key,
                "annual_return": item.get("annual_return"),
                "max_drawdown": item.get("max_drawdown"),
                "sharpe": item.get("sharpe"),
                "n_codes": item.get("n_codes"),
            }
        )
    # 买入持有是分母，排在最后比排在中间更不容易被当成一条候选策略
    rows.sort(key=lambda row: row["key"] == "buy-and-hold")

    bar = None
    if isinstance(typical, dict):
        bar = typical.get("sharpe")
    if bar is None:
        bar = _median_of([row["sharpe"] for row in rows if row["key"] != "buy-and-hold"])

    delta: float | None = None
    underperforms: bool | None = None
    if project_sharpe is not None and bar is not None:
        delta = float(project_sharpe) - float(bar)
        underperforms = delta < -_EPS

    return {
        "available": True,
        "reason": None,
        "mode": mode,
        "window": window,
        "pool_size": len(pool) if pool else None,
        "typical": typical,
        "n_rows": (typical or {}).get("n_rows") if isinstance(typical, dict) else None,
        "per_strategy": rows,
        "project_sharpe": project_sharpe,
        "delta": delta,
        "underperforms": underperforms,
    }


def _pct(value: Any) -> str:
    return "—" if value is None else f"{float(value) * 100:+.2f}%"


def _num(value: Any, digits: int = 3) -> str:
    return "—" if value is None else f"{float(value):.{digits}f}"


def verdict_sentence(result: dict[str, Any]) -> str:
    """一句话结论（日报、准入报告、页面共用同一句措辞）。"""
    if not result.get("available"):
        return str(result.get("reason") or "基准盘不可用")
    delta = result.get("delta")
    if delta is None:
        return "本项目参数夏普缺失，无法与基准盘中位数比较。"
    bar = (result.get("typical") or {}).get("sharpe")
    if result.get("underperforms"):
        return (
            f"本项目被验证参数中位夏普 {float(result['project_sharpe']):+.3f} vs 基准中位 "
            f"{float(bar):+.3f}（差 {delta:+.3f}）→ **未跑赢公开战法基准**："
            "先解释它凭什么值得上线，再谈参数优化。"
        )
    return (
        f"本项目被验证参数中位夏普 {float(result['project_sharpe']):+.3f} vs 基准中位 "
        f"{float(bar):+.3f}（差 {delta:+.3f}）→ 高于公开战法典型水平（仍需过 DSR 闸门）。"
    )


def summary_lines(
    panel: dict[str, Any] | None = None,
    *,
    project_sharpe: float | None = None,
    mode: str = "close",
) -> list[str]:
    """人类可读的多行摘要（明细 + 中位数 + 与本项目的差距）。"""
    result = compare(panel, project_sharpe=project_sharpe, mode=mode)
    if not result["available"]:
        return [str(result.get("reason") or "基准盘不可用")]

    lines: list[str] = []
    window = result.get("window") or ["?", "?"]
    lines.append(
        f"区间 {window[0]} ~ {window[1]}，{result['mode']} 口径，"
        f"池内 {result.get('pool_size') or '?'} 个标的"
    )
    for row in result["per_strategy"]:
        lines.append(
            f"  {str(row['label'])[:18]:20s} 年化 {_pct(row['annual_return']):>9s}  "
            f"回撤 {_pct(row['max_drawdown']):>9s}  夏普 {_num(row['sharpe']):>7s}"
        )
    typical = result.get("typical") or {}
    if typical:
        lines.append(
            f"  {'池内战法中位数':20s} 年化 {_pct(typical.get('annual_return')):>9s}  "
            f"回撤 {_pct(typical.get('max_drawdown')):>9s}  夏普 "
            f"{_num(typical.get('sharpe')):>7s}（{result.get('n_rows')} 条明细）"
        )
    lines.append(verdict_sentence(result))
    return lines


def daily_block(
    *,
    panel_path: Path | str | None = None,
    validation_path: Path | str | None = None,
    mode: str = "close",
) -> dict[str, Any] | None:
    """日报用：一次读齐基准盘与参数夏普，返回结构化块。

    任何一步失败都返回 ``None`` 而不是抛错——日报不能因为基准盘坏了而失败。
    """
    try:
        panel = load_panel(panel_path)
        project = project_sharpe_median(path=validation_path)
        result = compare(panel, project_sharpe=project, mode=mode)
    except Exception:  # noqa: BLE001 - 基准盘是增益信息，绝不能拖垮日报
        return None
    result["verdict"] = verdict_sentence(result)
    return result


__all__ = [
    "DEFAULT_PANEL_PATH",
    "DEFAULT_VALIDATION_PATH",
    "MISSING_PANEL_HINT",
    "MODES",
    "compare",
    "daily_block",
    "load_json",
    "load_panel",
    "project_sharpe_median",
    "summary_lines",
    "verdict_sentence",
]
