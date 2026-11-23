"""阶段 3：样本外测试 + 参数敏感性 + 统计显著性 + 滚动样本外（walk-forward）。

为什么必须做这几件事
--------------------
1. **样本外测试**：全样本回测的结果可能是"拟合出来的"。把区间切成
   训练段与验证段，看策略在**没见过的数据**上是否还成立。
2. **参数敏感性**：把参数在合理范围内微调，若表现剧烈变化，说明原参数
   是运气而非规律（过拟合的典型特征）。
3. **统计显著性**：年化 2%~3% 在 1600 天样本上很可能只是噪声。
   这里用日收益序列做单样本 t 检验，看均值是否显著大于 0。

F05 之后的口径（D5：训练段选参 + 验证段单次评估）
------------------------------------------------
* 参数敏感性**只在训练段**扫描，据此选出每个账户的参数，结果落盘
  ``data/selected_params.json``（含 selected_on / window / params / rule）。
* 主流程从该文件读参数，**验证段（OOS）只评估一次**——不在验证段上
  反复扫描、反复调参，否则样本外就不干净了。
* ``--walk-forward``：按年滚动（train=前 3 年 / test=第 4 年），逐年重选
  参数、只在 test 段评估，汇总 OOS 收益与 t 检验，写 ``data/walk_forward.json``。
* 失效参数检测：多档取值回测结果完全相同 → 写 ``payload["warnings"]``
  并在终端报警，不再静默打印相同数字。
* ``--fill next_open``：额外跑一遍「次日开盘价成交」保守对照，与收盘主口径
  并列输出（不替换默认）。

**诚实前提**：本项目**不基于这些结果去自动改 config**。选参结果只用于
把验证流程做干净，且可能是「某策略无优势应下线」的结论，而不是继续调参。

用法::
    python scripts/validate_strategies.py --out data/validation.json
    python scripts/validate_strategies.py --only oos
    python scripts/validate_strategies.py --fill next_open --out data/validation.json
    python scripts/validate_strategies.py --walk-forward --out data/walk_forward.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from statistics import mean, stdev
from typing import Any

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.analysis.holdout import (  # noqa: E402
    DEV_END,
    DEV_START,
    HOLDOUT_END,
    HOLDOUT_START,
    PARAMS_LOCK_PATH,
    HoldoutViolation,
    ParamsDrift,
    count_holdout_accesses,
    ensure_train_only,
    freeze_params,
    guard_range,
    verify_params,
)
from app.config import load_settings  # noqa: E402
from app.sim.metrics import compute_metrics  # noqa: E402
from app.sim.runner import SimRunner  # noqa: E402

#: 训练段 / 开发验证段。**真正的样本外 holdout 见 app.analysis.holdout**：
#: 2025+ 已从 VALID 里切走，本脚本默认不得触碰，除非 ``--eval-holdout`` 显式盖章。
TRAIN = (date(2020, 1, 2), date(2022, 12, 31))
VALID = (DEV_START, DEV_END)
HOLDOUT = (HOLDOUT_START, HOLDOUT_END)

#: F05-1：参数敏感性只在**训练段**扫描（早先是全区间 TRAIN[0]~VALID[1]）。
SENSITIVITY_WINDOW = TRAIN

#: 产物路径（可由 --out 覆盖 validation.json；这两个是固定落点）
SELECTED_PARAMS_PATH = ROOT / "data" / "selected_params.json"
WALK_FORWARD_PATH = ROOT / "data" / "walk_forward.json"

#: F05-1：选参规则（写进 selected_params.json，便于复现）
SELECTION_RULE = "训练段总收益最大（max_total_return）；失效参数不参与选择，保留当前配置"

#: 参数敏感性：对每个策略挑 2~3 个最关键的参数，做 ± 扰动
SENSITIVITY: dict[str, list[tuple[str, list]]] = {
    "trend-guard": [
        ("slow_window", [90, 120, 150]),
        ("target_vol", [0.09, 0.12, 0.16]),
        ("rebalance_days", [10, 20, 40]),
    ],
    "inv-vol": [
        ("vol_window", [40, 60, 90]),
        ("momentum_window", [60, 120, 180]),
        ("smoothing", [0.20, 0.35, 0.60]),
    ],
    "dual-momentum": [
        ("lookback_days", [60, 120, 180]),
        ("top_n", [1, 2, 3]),
        ("switch_buffer", [0.0, 0.02, 0.05]),
    ],
}

#: F05-3：已知「被覆盖而失效」的参数说明（复核结论写进报警里）。
#: 2026-11-13（Tier D）：target_vol 已改为「regime 相对档位 × 配置系数」，
#: 不再被覆盖，故移除此处的失效说明；若仍报警，按通用提示复核。
INEFFECTIVE_PARAM_NOTES: dict[str, str] = {}


def _centered_values(values: list, current: object) -> list:
    """把固定扰动表**围绕账户当前配置**平移（L-30）。

    早先表里写的是"默认值 ±1 档"。如果用户改了 config.yaml，
    敏感性测试仍在测旧默认值附近，基准行甚至不在扫描范围里。
    现在以当前配置为准：当前值已在表中就不动；不在则整体平移，
    使中间档等于当前值，保持原来的档距。
    """
    if not values or current is None:
        return list(values)
    try:
        numeric = [float(v) for v in values]
        cur = float(current)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return list(values)
    if cur in numeric:
        return list(values)
    mid = numeric[len(numeric) // 2]
    offset = cur - mid
    out: list = []
    for original, value in zip(values, numeric, strict=False):
        shifted = value + offset
        if isinstance(original, int) and float(shifted).is_integer():
            out.append(int(shifted))
        else:
            out.append(round(shifted, 6))
    return out


@dataclass
class SegmentResult:
    """一个区间内的一个策略结果。"""

    account: str
    strategy: str
    segment: str
    start: date
    end: date
    days: int = 0
    total_return: float = 0.0
    annual_return: float | None = None
    max_drawdown: float = 0.0
    sharpe: float | None = None
    trades: int = 0
    t_stat: float | None = None
    p_value: float | None = None
    significant: bool = False
    daily_returns: list[float] = field(default_factory=list)
    #: F05-4：按平仓交易统计的胜率与盈亏因子（从成交流水配对买卖计算）
    win_rate: float | None = None
    profit_factor: float | None = None

    def to_dict(self) -> dict:
        return {
            "account": self.account,
            "strategy": self.strategy,
            "segment": self.segment,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "days": self.days,
            "total_return": round(self.total_return, 4),
            "annual_return": None if self.annual_return is None else round(self.annual_return, 4),
            "max_drawdown": round(self.max_drawdown, 4),
            "sharpe": None if self.sharpe is None else round(self.sharpe, 3),
            "trades": self.trades,
            "t_stat": None if self.t_stat is None else round(self.t_stat, 3),
            "p_value": None if self.p_value is None else round(self.p_value, 4),
            "significant_at_5pct": self.significant,
            "win_rate": None if self.win_rate is None else round(self.win_rate, 4),
            "profit_factor": None if self.profit_factor is None else round(self.profit_factor, 3),
        }


def _norm_cdf(z: float) -> float:
    """标准正态 CDF（用 math.erf，避免引入 scipy 依赖）。"""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def t_test_mean_zero(returns: list[float]) -> tuple[float | None, float | None, bool]:
    """单样本 t 检验：日收益均值是否显著大于 0（单尾）。

    Returns:
        (t 统计量, 单尾 p 值, 是否在 5% 水平显著)。样本不足返回 (None, None, False)。

    说明：这里用正态近似而不是 t 分布查表——样本量在数百以上时两者几乎一致，
    而引入 scipy 只为查表不值得。样本 < 30 时不给结论。
    """
    clean = [r for r in returns if r is not None and math.isfinite(r)]
    if len(clean) < 30:
        return None, None, False
    avg = mean(clean)
    sd = stdev(clean)
    if sd <= 1e-12:
        return None, None, False
    t_stat = avg / (sd / math.sqrt(len(clean)))
    p_value = 1.0 - _norm_cdf(t_stat)  # 单尾：H1 为 均值 > 0
    return t_stat, p_value, p_value < 0.05


def apply_fill_mode(engine: Any, fill: str) -> None:
    """F05-5：``--fill next_open`` 保守对照。

    引擎在「执行日」用 ``market.snapshot(code, day).close`` 成交。这里把
    ``snapshot()`` 包装一层，让返回的成交参考价改为**当日开盘价**；
    ``price()``（估值）与 ``bar_history()``（策略输入）保持不变，
    因此权益曲线口径不漂移，只有成交价更保守。

    场外基金净值没有开盘价时退化为收盘价，并在终端标注为近似口径。
    """
    if fill != "next_open" or getattr(engine, "market", None) is None:
        return
    market = engine.market
    original = market.snapshot

    def _open_snapshot(code: str, day: date):  # noqa: ANN202 - 返回 MarketSnapshot | None
        snap = original(code, day)
        if snap is None:
            return None
        open_price = getattr(snap, "open", None)
        if not open_price or open_price <= 0:
            return snap  # 场外基金无开盘价：退化为收盘价
        return replace(
            snap,
            close=open_price,
            high=max(snap.high, open_price),
            low=min(snap.low, open_price),
        )

    market.snapshot = _open_snapshot


def pair_trades_pnl(records: list[dict]) -> list[dict]:
    """F05-4：从成交流水按 FIFO **配对买卖**，给每笔卖出补已实现盈亏。

    近似口径：``pnl = 卖出价 × 已配对份额 − 买入成本``，不含逐笔费用分摊；
    引擎 ``_trades_buffer`` 若可用（含费用、含滑点）会优先用其精确 pnl。
    这样 win_rate / profit_factor 不再是写死的 ``"pnl": None``。
    """
    lots: dict[str, list[list[float]]] = {}  # code -> [[剩余份额, 买入价], ...]
    out: list[dict] = []
    for record in records:
        item = dict(record)
        code = str(item.get("code", ""))
        side = str(item.get("side", ""))
        shares = float(item.get("shares") or 0.0)
        price = float(item.get("price") or 0.0)
        if side == "buy" and shares > 0:
            lots.setdefault(code, []).append([shares, price])
            item["pnl"] = None
        elif side == "sell" and shares > 0:
            remaining = shares
            cost = 0.0
            queue = lots.setdefault(code, [])
            while remaining > 1e-9 and queue:
                lot = queue[0]
                take = min(remaining, lot[0])
                cost += take * lot[1]
                lot[0] -= take
                remaining -= take
                if lot[0] <= 1e-9:
                    queue.pop(0)
            paired_shares = shares - remaining
            item["pnl"] = price * paired_shares - cost
            if remaining > 1e-9:
                item["pnl_note"] = "卖出份额超过已配对买入，pnl 为部分配对（近似）"
        else:
            item["pnl"] = None
        out.append(item)
    return out


def _build_trades_frame(engine: Any, account_id: str, trade_log: list[dict]) -> pd.DataFrame | None:
    """构造 compute_metrics 需要的成交流水（含 pnl）。

    优先用引擎 ``_trades_buffer``（每笔 sell 的 pnl 已含费用/滑点，是内存版
    sim_trade 的准确口径）；不可用时退回 ``pair_trades_pnl`` 的 FIFO 近似。
    """
    buffer = list((getattr(engine, "_trades_buffer", {}) or {}).get(account_id, []))
    if buffer:
        rows = [
            {
                "trade_date": r.get("trade_date"),
                "side": r.get("side"),
                "amount": r.get("amount", 0.0),
                "pnl": r.get("pnl"),
                "total_fee": r.get("total_fee", 0.0),
            }
            for r in buffer
        ]
        return pd.DataFrame(rows)
    paired = pair_trades_pnl(trade_log)
    return pd.DataFrame(paired) if paired else None


def run_segment(
    runner: SimRunner,
    account_id: str,
    strategy: str,
    segment: str,
    start: date,
    end: date,
    *,
    params_override: dict | None = None,
    fill: str = "close",
) -> SegmentResult:
    """在指定区间内跑一段模拟仓（不落库，纯内存）。

    Args:
        params_override: 覆盖该账户策略参数（F05-1 验证段用选中参数）。
        fill: ``close``（默认，收盘价成交）或 ``next_open``（保守对照）。
    """
    result = SegmentResult(
        account=account_id, strategy=strategy, segment=segment, start=start, end=end
    )
    engine = runner.build_engine(start=start, end=end, restore=False)
    if account_id not in engine.accounts:
        return result
    if params_override:
        from app.strategies import build_strategy

        engine._strategies[account_id] = build_strategy(strategy, dict(params_override))
    apply_fill_mode(engine, fill)
    days = runner.signal_days(start, end)
    if not days:
        return result

    curve: list[dict] = []
    trade_log: list[dict] = []

    def on_day(day_result) -> None:  # noqa: ANN001
        curve.append({"trade_date": day_result.trade_date, "equity": day_result.equity})
        for order in day_result.orders:
            trade_log.append(
                {
                    "trade_date": day_result.trade_date,
                    "code": order.code,
                    "side": order.side,
                    "amount": order.amount,
                    "price": order.price,
                    "shares": order.shares,
                    "pnl": None,
                }
            )

    engine.run(account_id, days, persist=False, on_day=on_day)

    if not curve:
        return result
    frame = pd.DataFrame(curve)
    equity = frame["equity"].astype(float)
    daily = equity.pct_change().dropna().tolist()

    trades_frame = _build_trades_frame(engine, account_id, trade_log)
    metrics = compute_metrics(
        account_id=account_id,
        strategy=strategy,
        equity_curve=frame,
        trades=trades_frame,
        initial_cash=engine.accounts[account_id].initial_cash,
    )
    result.days = metrics.days
    result.total_return = metrics.total_return
    result.annual_return = metrics.annual_return
    result.max_drawdown = metrics.max_drawdown
    result.sharpe = metrics.sharpe
    # 注意：用 on_day 回调里累计的成交笔数，而不是读引擎的 _trades_buffer。
    # 后者在 persist=False 时不会被消费，早先版本跨账户会互相污染。
    result.trades = len(trade_log)
    result.win_rate = metrics.win_rate
    # profit_factor 在无亏损交易时为 inf，JSON 里不允许 Infinity → 记 None 并留痕。
    pf = metrics.profit_factor
    result.profit_factor = None if pf is None or (isinstance(pf, float) and math.isinf(pf)) else pf
    result.daily_returns = daily
    result.t_stat, result.p_value, result.significant = t_test_mean_zero(daily)
    return result


def _run_with_param(
    runner: SimRunner,
    account_id: str,
    strategy: str,
    override: dict,
    start: date,
    end: date,
    *,
    fill: str = "close",
):
    """用覆盖后的参数跑一遍，返回 (指标, 成交笔数)；无数据时返回 None。

    成交笔数从 `on_day` 回调里累计，**不读引擎内部的 `_trades_buffer`**：
    后者在 persist=False 时不被消费，会跨账户残留并互相污染。
    """
    from app.strategies import build_strategy

    engine = runner.build_engine(start=start, end=end, restore=False)
    if account_id not in engine.accounts:
        return None
    # 必须叠加在**账户当前配置**之上：早先只传 {param: value}，
    # 其余参数回落到类默认值——扫描的不是账户真实配置，结论不可比（Tier D）。
    base = _full_params_by_account(runner, [(account_id, strategy)]).get(account_id, {})
    engine._strategies[account_id] = build_strategy(strategy, {**base, **override})
    apply_fill_mode(engine, fill)
    days = runner.signal_days(start, end)
    if not days:
        return None

    curve: list[dict] = []
    counters = {"trades": 0}

    def on_day(day_result) -> None:  # noqa: ANN001
        curve.append({"trade_date": day_result.trade_date, "equity": day_result.equity})
        counters["trades"] += len(day_result.orders)

    engine.run(account_id, days, persist=False, on_day=on_day)
    if not curve:
        return None
    metrics = compute_metrics(
        account_id=account_id,
        strategy=strategy,
        equity_curve=pd.DataFrame(curve),
        initial_cash=engine.accounts[account_id].initial_cash,
    )
    return metrics, counters["trades"]


def fmt_pct(value: float | None, digits: int = 1) -> str:
    return "—" if value is None else f"{value * 100:+.{digits}f}%"


def fmt_num(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


# ---------------------------------------------------------------------------
# F05-1 / F05-3：训练段选参、失效参数检测、selected_params.json
# ---------------------------------------------------------------------------


def scan_sensitivity(
    runner: SimRunner,
    accounts: list[tuple[str, str]],
    window: tuple[date, date],
    *,
    fill: str = "close",
    record: bool = True,
) -> list[dict]:
    """在给定窗口做参数敏感性扫描，返回逐档结果记录。

    ``record=True`` 时把每一档登记进累计试验簿（``data/trials.jsonl``）。
    多重检验的族规模必须用**累计**试验数，单轮 27 组会系统性低估。
    """
    # 选参窗口一旦碰到 holdout 直接报错——不靠调用方自觉。
    guard_range(
        window[0],
        window[1],
        purpose="参数敏感性扫描（选参）",
        caller="validate_strategies.scan_sensitivity",
    )
    records: list[dict] = []
    for account_id, strategy in accounts:
        for param, values in SENSITIVITY.get(strategy, []):
            current = _current_value(runner, account_id, param)
            for value in _centered_values(values, current):
                run = _run_with_param(
                    runner, account_id, strategy, {param: value}, window[0], window[1], fill=fill
                )
                if run is None:
                    continue
                metrics, trade_count = run
                records.append(
                    {
                        "account": account_id,
                        "strategy": strategy,
                        "param": param,
                        "value": value,
                        "total_return": round(metrics.total_return, 4),
                        "annual_return": None
                        if metrics.annual_return is None
                        else round(metrics.annual_return, 4),
                        "max_drawdown": round(metrics.max_drawdown, 4),
                        "sharpe": None if metrics.sharpe is None else round(metrics.sharpe, 3),
                        "trades": trade_count,
                        "window": [window[0].isoformat(), window[1].isoformat()],
                    }
                )
    if record and records:
        from app.analysis import trials as trial_registry

        trial_registry.record_scan(
            records,
            family=f"scan:{window[0].isoformat()}~{window[1].isoformat()}",
            script="validate_strategies.py",
        )
    return records


def detect_ineffective_params(records: list[dict]) -> list[dict]:
    """F05-3：多档取值结果完全相同 → 失效参数报警（不再静默打印相同数字）。

    按 (account, param) 分组；组内 ``total_return`` 全相等且样本 >= 2 时产警。
    ``target_vol`` 额外复核 REGIME_BEHAVIOR 并标注「regime_adaptive=true 下不生效」。
    """
    grouped: dict[tuple[str, str], list[dict]] = {}
    for record in records:
        grouped.setdefault((record["account"], record["param"]), []).append(record)

    #: 这些参数依赖**横截面宽度**（同时通过闸门的标的数）。池子只有 1 只
    #: 标的能过关时，top_n / 调仓缓冲 / 波动窗口都不会改变权重——是"不可识别"，
    #: 不是代码失效。不能把两者混为一谈（Tier D 复核结论）。
    breadth_dependent = {"top_n", "switch_buffer", "vol_window"}

    warnings: list[dict] = []
    for (account, param), rows in grouped.items():
        returns = [r["total_return"] for r in rows if r.get("total_return") is not None]
        if len(returns) >= 2 and max(returns) - min(returns) <= 1e-12:
            note = INEFFECTIVE_PARAM_NOTES.get(
                param, "多档取值回测结果完全相同，疑似该参数未生效（需复核覆盖路径）"
            )
            diagnosis = "unknown"
            if param in breadth_dependent:
                diagnosis = "unidentifiable_in_universe"
                note += (
                    "（可能是当前标的池/市况下同时通过闸门的标的不足，"
                    "参数没有发挥作用的空间；扩池或市况变化后需复测）"
                )
            warnings.append(
                {
                    "type": "ineffective_param",
                    "diagnosis": diagnosis,
                    "account": account,
                    "param": param,
                    "values": [r["value"] for r in rows],
                    "total_return": returns[0],
                    "note": note,
                }
            )
    return warnings


def _full_params_by_account(runner: SimRunner, accounts: list[tuple[str, str]]) -> dict[str, dict]:
    """每个账户的**完整**当前参数（默认参数 + 配置覆盖），作为选参基线。"""
    from app.strategies import build_strategy

    out: dict[str, dict] = {}
    for account_id, strategy in accounts:
        for account in runner.accounts():
            if account.id == account_id:
                base = dict(account.params or {})
                out[account_id] = dict(build_strategy(strategy, base).params)
                break
    return out


def select_params_from_sensitivity(
    records: list[dict],
    base_params: dict[str, dict],
    warnings: list[dict] | None = None,
) -> dict[str, dict]:
    """F05-1：从训练段敏感性结果按 max(total_return) 选每账户参数。

    失效参数（报警里的 (account, param)）不参与选择，保留当前配置值。
    """
    ineffective = {(w["account"], w["param"]) for w in (warnings or [])}
    best_by_account: dict[str, dict] = {}
    for record in records:
        key = (record["account"], record["param"])
        if key in ineffective:
            continue
        current = best_by_account.setdefault(record["account"], {}).get(record["param"])
        if current is None or record["total_return"] > current["total_return"]:
            best_by_account[record["account"]][record["param"]] = {
                "value": record["value"],
                "total_return": record["total_return"],
            }
    out: dict[str, dict] = {}
    for account, base in base_params.items():
        params = dict(base)
        for param, best in best_by_account.get(account, {}).items():
            params[param] = best["value"]
        out[account] = params
    return out


def write_selected_params(
    params: dict[str, dict], warnings: list[dict], path: Path | None = None
) -> dict:
    """F05-1：写 selected_params.json（selected_on / window / params / rule）。"""
    payload = {
        "generated_at": date.today().isoformat(),
        "selected_on": "train",
        "window": [TRAIN[0].isoformat(), TRAIN[1].isoformat()],
        "params": params,
        "rule": SELECTION_RULE,
        "ineffective_params": warnings,
        "note": (
            "参数选择只在训练段进行；验证段（OOS）只用本文件参数评估一次。"
            "本文件是建议记录，不会自动写入 config.yaml。"
        ),
    }
    target = path or SELECTED_PARAMS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def load_selected_params(path: Path | None = None) -> dict[str, dict]:
    """读 selected_params.json；不存在/损坏时返回空 dict 由调用方降级标注。"""
    target = path or SELECTED_PARAMS_PATH
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return dict(data.get("params") or {})
    except (OSError, ValueError, TypeError):
        return {}


# ---------------------------------------------------------------------------
# F05-1：训练段评估 + 验证段单次评估（OOS 只一次）
# ---------------------------------------------------------------------------


def run_oos_segments(
    runner: SimRunner,
    accounts: list[tuple[str, str]],
    params_by_account: dict[str, dict],
    *,
    run_segment_fn=None,
    fill: str = "close",
) -> dict:
    """训练段用默认参数各评估一次；验证段用选中参数**只评估一次**。

    ``run_segment_fn`` 可注入（测试用），签名与 ``run_segment`` 一致。
    返回 dict 含 train / valid 结果(已 to_dict)、valid_eval_count。
    """
    fn = run_segment_fn or run_segment
    out: dict[str, Any] = {"train": [], "valid": [], "valid_eval_count": 0}
    for account_id, strategy in accounts:
        train_result = fn(runner, account_id, strategy, "训练", TRAIN[0], TRAIN[1], fill=fill)
        out["train"].append(train_result.to_dict())
        valid_result = fn(
            runner,
            account_id,
            strategy,
            "验证",
            VALID[0],
            VALID[1],
            params_override=params_by_account.get(account_id),
            fill=fill,
        )
        out["valid"].append(valid_result.to_dict())
        out["valid_eval_count"] += 1
    return out


# ---------------------------------------------------------------------------
# F05-2：按年滚动 walk-forward
# ---------------------------------------------------------------------------


def walk_forward_folds(
    first_year: int | None = None,
    last_year: int | None = None,
    train_years: int = 3,
) -> list[dict]:
    """按年滚动窗口：train=前 3 年 / test=第 4 年，逐年一条 fold。

    test 年**不得越过开发验证段**（默认到 2024）；2025+ 属于 holdout，
    传入更大的 ``last_year`` 直接报错而不是悄悄跑。
    """
    start_year = first_year or TRAIN[0].year
    # 2025+ 已划入 holdout：默认与显式传入都不得越过 2024。
    dev_end_year = min(VALID[1].year, 2024)
    end_year = last_year or dev_end_year
    if end_year > dev_end_year:
        raise HoldoutViolation(
            f"walk-forward test 年 {end_year} 越过开发验证段终点 {dev_end_year}-12-31；"
            "2025 起属于 holdout，不参与滚动重选参数，也不得用作评估证据。"
        )
    folds: list[dict] = []
    for test_year in range(start_year + train_years, end_year + 1):
        train_start = date(test_year - train_years, 1, 1)
        train_end = date(test_year - 1, 12, 31)
        test_start = date(test_year, 1, 1)
        test_end = VALID[1] if test_year == end_year else date(test_year, 12, 31)
        folds.append(
            {
                "test_year": test_year,
                "train": [train_start.isoformat(), train_end.isoformat()],
                "test": [test_start.isoformat(), test_end.isoformat()],
                "train_start": train_start,
                "train_end": train_end,
                "test_start": test_start,
                "test_end": test_end,
            }
        )
    return folds


def run_walk_forward(
    runner: SimRunner,
    accounts: list[tuple[str, str]],
    folds: list[dict],
) -> dict:
    """逐年重选参数、只在 test 段评估，汇总 OOS 收益与 t 检验。"""
    base_params = _full_params_by_account(runner, accounts)
    payload: dict[str, Any] = {
        "generated_at": date.today().isoformat(),
        "window": [TRAIN[0].isoformat(), VALID[1].isoformat()],
        "rule": SELECTION_RULE,
        "train_years": 3,
        "folds": [],
        "oos_returns": [],
        "daily_returns": [],
        "warnings": [],
    }
    for fold in folds:
        records = scan_sensitivity(runner, accounts, (fold["train_start"], fold["train_end"]))
        warnings = detect_ineffective_params(records)
        payload["warnings"].extend(warnings)
        params_by_account = select_params_from_sensitivity(records, base_params, warnings)
        for account_id, strategy in accounts:
            guard_range(
                fold["test_start"],
                fold["test_end"],
                purpose=f"walk-forward test {fold['test_year']}",
                caller="validate_strategies.run_walk_forward",
            )
            seg = run_segment(
                runner,
                account_id,
                strategy,
                f"WF-{fold['test_year']}",
                fold["test_start"],
                fold["test_end"],
                params_override=params_by_account.get(account_id),
            )
            payload["folds"].append(
                {
                    "test_year": fold["test_year"],
                    "train_window": fold["train"],
                    "test_window": fold["test"],
                    "params": params_by_account.get(account_id, {}),
                    **seg.to_dict(),
                }
            )
            payload["oos_returns"].append(round(seg.total_return, 4))
            payload["daily_returns"].extend(seg.daily_returns)

    t_stat, p_value, significant = t_test_mean_zero(payload["daily_returns"])
    payload["t_stat"] = None if t_stat is None else round(t_stat, 3)
    payload["p_value"] = None if p_value is None else round(p_value, 4)
    payload["significant_at_5pct"] = significant
    payload["oos_mean_return"] = (
        round(mean(payload["oos_returns"]), 4) if payload["oos_returns"] else None
    )
    payload["verdict"] = (
        "OOS 日收益均值在 5% 水平显著为正（仍不能排除是这段行情的特例）"
        if significant
        else "OOS 日收益均值未显著大于 0：没有证据支持正收益（样本量物理限制）"
    )
    return payload


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _current_value(runner: SimRunner, account_id: str, param: str):
    """取账户当前生效的参数值（用于在表里标出基准行）。"""
    for account in runner.accounts():
        if account.id == account_id:
            from app.strategies import build_strategy

            return build_strategy(account.strategy, dict(account.params or {})).params.get(param)
    return None


def _write_admission_report(records: list[dict], selected_params: dict) -> None:
    """写 ``data/admission_report.json``：三态判定 + 无内部最优 + 参数一致性。

    不覆盖 ``validation.json``；族规模取累计试验数，不是单轮扫描数。
    """
    from app.analysis import admission
    from app.analysis import trials as trial_registry

    cumulative = trial_registry.cumulative_family_size()
    n_years = (SENSITIVITY_WINDOW[1] - SENSITIVITY_WINDOW[0]).days / 365.25
    report = admission.build_report(
        sensitivity_records=records,
        selected_params=selected_params,
        n_trials=cumulative["n_total"],
        n_years=n_years,
        window=SENSITIVITY_WINDOW,
        extra={"trial_family": cumulative},
    )
    path = Path(__file__).resolve().parent.parent / "data" / "admission_report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"  准入判定：{report['admission']['verdict_label']}（累计族规模 N={cumulative['n_total']}）")
    for reason in report["admission"]["reasons"]:
        print(f"    · {reason}")
    no_opt = [r for r in report["no_internal_optimum"] if not r["internal_optimum"]]
    if no_opt:
        print(f"  无内部最优：{len(no_opt)} 个参数（边界解或平台解，见报告）")
    if report["selected_vs_config"]["warning"]:
        print(f"  [警告] {report['selected_vs_config']['warning']}")
    print(f"  准入报告：{path}")


def main() -> int:
    parser = argparse.ArgumentParser(description="阶段 3 验证：样本外 / 敏感性 / 显著性 / 滚动样本外")
    parser.add_argument(
        "--only", choices=["oos", "sensitivity", "significance"], default=None,
        help="只跑指定部分（默认全部）",
    )
    parser.add_argument("--out", default=None, help="把 validation.json 导出到指定路径")
    parser.add_argument(
        "--fill", choices=["close", "next_open"], default="close",
        help="成交口径：close=收盘价（默认）；next_open=次日开盘价保守对照，与收盘口径并列输出",
    )
    parser.add_argument(
        "--walk-forward", action="store_true",
        help="按年滚动样本外（train=前3年/test=第4年），逐年重选参数、只在test段评估，产物 data/walk_forward.json",
    )
    parser.add_argument(
        "--walk-forward-out", default=None, help="walk-forward 产物路径（默认 data/walk_forward.json）",
    )
    parser.add_argument(
        "--eval-holdout", action="store_true",
        help=f"显式评估 holdout {HOLDOUT[0]}~{HOLDOUT[1]}：写访问日志 + 盖章，只用冻结参数评估一次",
    )
    parser.add_argument(
        "--freeze-only", action="store_true",
        help="只校验/生成 selected_params 的冻结锁（不跑回测）",
    )
    parser.add_argument(
        "--refreeze-params", action="store_true",
        help="参数确实变更时允许重写冻结锁（锁里保留 previous_sha256）",
    )
    args = parser.parse_args()

    # ---------------- 冻结锁：只校验/生成 ----------------
    if args.freeze_only:
        params = load_selected_params()
        if not params:
            print(f"未找到可冻结的参数：{SELECTED_PARAMS_PATH}")
            return 2
        try:
            lock = freeze_params(
                params, note="selected_params.json 冻结", force=args.refreeze_params
            )
        except ParamsDrift as exc:
            print(f"[拒绝] {exc}")
            return 2
        print(f"参数冻结锁：sha256={lock['sha256'][:16]}…  文件 {PARAMS_LOCK_PATH}")
        return 0

    settings = load_settings()
    runner = SimRunner(settings)
    accounts = [(a.id, a.strategy) for a in runner.accounts()]

    # 进入任何回测前先过守卫：默认区间不碰 holdout；若常量被改坏会立即报错。
    guard_range(TRAIN[0], TRAIN[1], purpose="训练段评估", caller="validate_strategies.py")
    guard_range(VALID[0], VALID[1], purpose="开发验证段评估", caller="validate_strategies.py")

    # ---------------- F05-2：滚动样本外（单独模式） ----------------
    if args.walk_forward:
        folds = walk_forward_folds()
        print("=" * 96)
        print("滚动样本外（walk-forward）：train=前 3 年 / test=第 4 年，逐年重选参数、只在 test 段评估")
        print("=" * 96)
        for fold in folds:
            print(f"  test {fold['test_year']}：train {fold['train'][0]}~{fold['train'][1]} -> test {fold['test'][0]}~{fold['test'][1]}")
        wf = run_walk_forward(runner, accounts, folds)
        wf_path = Path(args.walk_forward_out) if args.walk_forward_out else WALK_FORWARD_PATH
        wf_path.parent.mkdir(parents=True, exist_ok=True)
        wf_path.write_text(json.dumps(wf, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n  OOS 逐年收益：{wf['oos_returns']}")
        print(f"  OOS t 检验：t={fmt_num(wf['t_stat'], 3)}  p={fmt_num(wf['p_value'], 3)}  结论：{wf['verdict']}")
        if wf["warnings"]:
            print(f"  警告：检测到 {len(wf['warnings'])} 个失效参数（见产物 warnings）")
        print(f"\n已导出：{wf_path}")
        return 0

    payload: dict = {
        # H-5：产物必须自描述——没有生成时间与命令的数字承诺不可复现。
        "generated_at": date.today().isoformat(),
        "generated_by": "python scripts/validate_strategies.py --out data/validation.json",
        "train_window": [TRAIN[0].isoformat(), TRAIN[1].isoformat()],
        "valid_window": [VALID[0].isoformat(), VALID[1].isoformat()],
        "selection": {
            "selected_on": "train",
            "window": [TRAIN[0].isoformat(), TRAIN[1].isoformat()],
            "rule": SELECTION_RULE,
            "source": "data/selected_params.json",
        },
        "sensitivity_window": [SENSITIVITY_WINDOW[0].isoformat(), SENSITIVITY_WINDOW[1].isoformat()],
        "holdout_window": [HOLDOUT[0].isoformat(), HOLDOUT[1].isoformat()],
        "params_sha256": None,
        "fill": args.fill,
        # Tier D（2026-11-13）：target_vol 已改为「regime 档位 × 配置系数」，
        # 配置值不再被覆盖；字段保留仅为兼容旧产物的读取方。
        "regime_target_vol_overridden": False,
        "train": [],
        "valid": [],
        "sensitivity": [],
        "full": [],
        "warnings": [],
        "oos_eval_count": 0,
    }

    # ---------------- 0. 训练段选参（F05-1） ----------------
    # --only sensitivity / 默认全跑：重新扫描训练段并写 selected_params.json；
    # 其它模式只读已有文件，避免为了看 OOS 而重复扫描。
    # --eval-holdout 也不重选参数：样本外评估必须使用已冻结的参数。
    need_selection = args.only in (None, "sensitivity") and not args.eval_holdout
    sensitivity_records: list[dict] = []
    ineffective_warnings: list[dict] = []
    if need_selection:
        ensure_train_only(
            SENSITIVITY_WINDOW[0],
            SENSITIVITY_WINDOW[1],
            caller="validate_strategies.py 选参",
        )
        print("=" * 96)
        print(f"0. 训练段选参（敏感性扫描窗口 = TRAIN {SENSITIVITY_WINDOW[0]} ~ {SENSITIVITY_WINDOW[1]}）")
        print("=" * 96)
        sensitivity_records = scan_sensitivity(runner, accounts, SENSITIVITY_WINDOW)
        ineffective_warnings = detect_ineffective_params(sensitivity_records)
        base_params = _full_params_by_account(runner, accounts)
        selected_params = select_params_from_sensitivity(
            sensitivity_records, base_params, ineffective_warnings
        )
        write_selected_params(selected_params, ineffective_warnings)
        lock = freeze_params(
            selected_params, note="训练段选参结果冻结", force=args.refreeze_params
        )
        print(f"  已写入 {SELECTED_PARAMS_PATH}（规则：{SELECTION_RULE}）")
        print(f"  参数冻结：sha256={lock['sha256'][:16]}…（锁文件 {PARAMS_LOCK_PATH}）")
        _write_admission_report(sensitivity_records, selected_params)

    params_by_account = load_selected_params()
    if params_by_account:
        payload["params_sha256"] = verify_params(params_by_account)
    if not params_by_account:
        payload["warnings"].append(
            {
                "type": "degraded",
                "note": "未找到 data/selected_params.json，验证段退回账户默认参数（降级，非干净 OOS）",
            }
        )

    # 终端报警（F05-3）：失效参数不再静默打印相同数字
    if ineffective_warnings:
        print("\n[警告] 检测到失效参数（多档取值结果完全相同）：")
        for w in ineffective_warnings:
            print(f"  · {w['account']} / {w['param']}：{w['values']} 均 {fmt_pct(w['total_return'])}")
            print(f"    {w['note']}")
        payload["warnings"].extend(ineffective_warnings)

    # ---------------- 1. 样本外测试（VALID 只评估一次） ----------------
    if args.only in (None, "oos"):
        print()
        print("=" * 96)
        print("1. 样本外测试（训练段默认参数 / 验证段用训练段选中的参数，VALID 只评估一次）")
        print(f"   训练段 {TRAIN[0]} ~ {TRAIN[1]}   验证段 {VALID[0]} ~ {VALID[1]}")
        print("=" * 96)
        header = (
            f"{'账户':16s} {'区间':6s} {'天数':>5s} {'总收益':>9s} {'年化':>9s} "
            f"{'回撤':>9s} {'夏普':>7s} {'胜率':>7s} {'t值':>7s} {'p值':>7s} {'5%显著':>7s}"
        )
        print(header)
        print("-" * len(header))
        oos = run_oos_segments(runner, accounts, params_by_account)
        payload["train"] = oos["train"]
        payload["valid"] = oos["valid"]
        payload["oos_eval_count"] = oos["valid_eval_count"]
        for item in [*oos["train"], *oos["valid"]]:
            print(
                f"{item['account'][:16]:16s} {item['segment']:6s} {item['days']:>5d} "
                f"{fmt_pct(item['total_return']):>9s} {fmt_pct(item['annual_return']):>9s} "
                f"{fmt_pct(item['max_drawdown']):>9s} {fmt_num(item['sharpe']):>7s} "
                f"{fmt_pct(item['win_rate'], 0):>7s} {fmt_num(item['t_stat']):>7s} "
                f"{fmt_num(item['p_value'], 3):>7s} "
                f"{'是' if item['significant_at_5pct'] else '否':>7s}"
            )

        # F05-5：next_open 保守对照，与收盘口径并列（不替换默认）
        if args.fill == "next_open":
            print()
            print("  [对照] --fill next_open：成交价改用执行日开盘价（估值仍按收盘；基金无开盘价退化为收盘）")
            oos_open = run_oos_segments(runner, accounts, params_by_account, fill="next_open")
            payload["fill_comparison"] = {
                "close": {"train": oos["train"], "valid": oos["valid"]},
                "next_open": {"train": oos_open["train"], "valid": oos_open["valid"]},
                "note": "next_open 为保守对照口径（近似），不改变 close 主口径的结论",
            }
            for close_item, open_item in zip(oos["valid"], oos_open["valid"], strict=False):
                print(
                    f"    {close_item['account'][:16]:16s} 收盘 {fmt_pct(close_item['total_return']):>9s}"
                    f"  /  次日开盘 {fmt_pct(open_item['total_return']):>9s}"
                )

    # ---------------- 1b. holdout（显式盖章，只评估一次） ----------------
    if args.eval_holdout:
        print()
        print("=" * 96)
        print(f"1b. HOLD-OUT 评估（{HOLDOUT[0]} ~ {HOLDOUT[1]}；不选参、不调参，访问会写日志）")
        print("=" * 96)
        if not params_by_account:
            print("  [拒绝] 没有冻结参数，holdout 不评估（不允许用默认参数偷看）。")
            return 2
        prior = count_holdout_accesses()
        stamp = guard_range(
            HOLDOUT[0],
            HOLDOUT[1],
            allow_holdout=True,
            purpose="holdout 单次评估（不选参、不调参）",
            caller="validate_strategies.py --eval-holdout",
            params=params_by_account,
        )
        if prior:
            print(f"  [警告] holdout 已被访问 {prior} 次；本次结果不再是干净的样本外。")
        print(f"  盖章 {stamp['stamp']} → 日志 {stamp['log']}")
        payload["holdout"] = {
            "window": [HOLDOUT[0].isoformat(), HOLDOUT[1].isoformat()],
            "purpose": stamp["purpose"],
            "stamp": stamp["stamp"],
            "params_sha256": stamp.get("params_hash"),
            "prior_accesses": prior,
            "segments": [],
        }
        for account_id, strategy in accounts:
            seg = run_segment(
                runner,
                account_id,
                strategy,
                "HOLD-OUT",
                HOLDOUT[0],
                HOLDOUT[1],
                params_override=params_by_account.get(account_id),
                fill=args.fill,
            )
            payload["holdout"]["segments"].append(seg.to_dict())
            print(
                f"  {account_id[:16]:16s} {fmt_pct(seg.total_return):>9s} "
                f"年化 {fmt_pct(seg.annual_return):>9s} 回撤 {fmt_pct(seg.max_drawdown):>9s} "
                f"t={fmt_num(seg.t_stat):>7s}"
            )

    # ---------------- 2. 参数敏感性（训练段） ----------------
    if args.only in (None, "sensitivity"):
        print()
        print("=" * 96)
        print(f"2. 参数敏感性（窗口 = TRAIN {SENSITIVITY_WINDOW[0]} ~ {SENSITIVITY_WINDOW[1]}；**不用结果调参**）")
        print("=" * 96)
        payload["sensitivity"] = sensitivity_records
        for account_id, strategy in accounts:
            rows = [r for r in sensitivity_records if r["account"] == account_id]
            if not rows:
                continue
            print(f"\n--- {account_id}（{strategy}）训练段 {SENSITIVITY_WINDOW[0]} ~ {SENSITIVITY_WINDOW[1]} ---")
            header2 = f"  {'参数':16s} {'取值':>8s} {'总收益':>10s} {'年化':>9s} {'回撤':>9s} {'夏普':>7s} {'交易':>5s}"
            print(header2)
            for row in rows:
                print(
                    f"  {row['param']:16s} {str(row['value']):>8s} {fmt_pct(row['total_return']):>10s} "
                    f"{fmt_pct(row['annual_return']):>9s} {fmt_pct(row['max_drawdown']):>9s} "
                    f"{fmt_num(row['sharpe']):>7s} {row['trades']:>5d}"
                )

    # ---------------- 3. 统计显著性（全区间）----------------
    if args.only in (None, "significance"):
        print()
        print("=" * 96)
        print("3. 全区间统计显著性（日收益单样本 t 检验，H1：均值 > 0）")
        print("=" * 96)
        header3 = f"{'账户':16s} {'天数':>5s} {'年化':>9s} {'夏普':>7s} {'t值':>7s} {'单尾p':>7s} {'5%显著':>7s}  结论"
        print(header3)
        print("-" * len(header3))
        for account_id, strategy in accounts:
            result = run_segment(runner, account_id, strategy, "全区间", TRAIN[0], VALID[1])
            payload["full"].append(result.to_dict())
            if result.t_stat is None:
                verdict = "样本不足，无法判断"
            elif result.significant:
                verdict = "显著为正（但不能排除是这段行情的特例）"
            elif result.t_stat > 0:
                verdict = "**不显著**：无法区分于运气"
            else:
                verdict = "**不显著且为负**：没有证据支持正收益"
            print(
                f"{account_id[:16]:16s} {result.days:>5d} {fmt_pct(result.annual_return):>9s} "
                f"{fmt_num(result.sharpe):>7s} {fmt_num(result.t_stat):>7s} "
                f"{fmt_num(result.p_value, 3):>7s} {'是' if result.significant else '否':>7s}  {verdict}"
            )

    print()
    print("=" * 96)
    print("解读提示（务必读完）")
    print("=" * 96)
    print("  · 样本外测试才是关键：训练段表现好、验证段崩掉 = 过拟合。")
    print("  · 参数敏感性只在训练段做；验证段只用选中的参数评估一次。")
    print("  · **统计不显著是常态**。1600 天样本上问不出 2%~3% 年化的显著性，")
    print("    这不是策略的错，而是样本量的物理限制。所以不要拿这些数字当预期收益。")
    print("  · 历史回测不代表未来收益；本程序不会下单，不构成投资建议。")

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n已导出：{out}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except HoldoutViolation as exc:
        print(f"\n[拒绝] {exc}")
        raise SystemExit(2) from exc
    except ParamsDrift as exc:
        print(f"\n[拒绝] {exc}")
        raise SystemExit(2) from exc
