"""公开战法基准盘：把流传最广的几条战法在同一池子、同一区间、同一成本模型下跑一遍。

为什么要有这个脚本
------------------
`docs/win-rate-review`、`docs/pick-logic-review` 反复出现同一个问题：
「这条策略 92% 胜率 / +6% 收益」到底算好还是算差？**没有分母就没有答案。**
公开资料里的战法（双均线、月定投、网格、20 日动量闸门）恰好是这个分母——
它们不需要任何独家数据，任何人都能复现，因此是「策略有没有超额」的最低标准线。

口径（必须和主项目一致，否则比较无效）
------------------------------------
* 区间：`TRAIN_START ~ DEV_END`（2020-01-02 ~ 2024-12-31）。
  **不碰 HOLDOUT**：基准盘只是同期对照，一旦用上 2025 年之后的数据，
  就等于把干净样本外样本用来选"基准长什么样"，HOLDOUT 就废了。
* 池子：A/B/C 三个模拟账户的 universe 并集（都是 ETF），
  同一标的在不同账户里重复只算一次。
* 成本：`backtest_*` 内部统一走 `app.sim.broker.compute_fees`
  （佣金/印花税/过户费/滑点），与模拟仓同一套参数。
* 成交口径：`close`（默认，T+1 收盘价）为主，`next_open`（T+1 开盘价）为保守对照。
  只对「有成交口径参数」的战法跑 next_open；定投/网格/买入持有在该模式下
  与 close 完全相同，重复跑只会让表变长。

用法::

    python scripts/baseline_panel.py              # 跑基准盘并打印
    python scripts/baseline_panel.py --quiet      # 只写 data/baseline_panel.json

输出：data/baseline_panel.json
    rows    —— 每条战法 × 每个标的的明细（年化/回撤/夏普/胜率/交易数/基准）
    summary —— 每条战法在池子上的**中位数**（跨标的取中位数，不是平均：
               个别标的极端值不应主导结论），外加池内所有战法的中位数行
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

#: A/B/C 三个账户 universe 的并集（config.yaml simulation.accounts）。
#: 全部是 ETF：同一资产类型，成本模型与整手规则一致，比较才有意义。
POOL: tuple[str, ...] = (
    "510300",  # 沪深300ETF
    "510500",  # 中证500ETF
    "511010",  # 国债ETF
    "511260",  # 十年国债ETF
    "510050",  # 上证50ETF
    "159915",  # 创业板ETF
    "588000",  # 科创50ETF
)

OUTPUT = DATA / "baseline_panel.json"

#: 指标列（跨标的取中位数用同一份定义）
METRIC_KEYS: tuple[str, ...] = (
    "total_return",
    "annual_return",
    "max_drawdown",
    "sharpe",
    "win_rate",
    "trade_count",
    "benchmark_return",
)


@dataclass(frozen=True)
class Strategy:
    """一条基准战法的描述。

    `strategy` 是 `run_backtest` 的入口名；`params` 直接透传（fast/slow 等）；
    `modes` 是这条战法需要跑的口径——不含 `next_open` 的战法在该模式下
    与 close 完全等价，不重复跑。
    """

    key: str
    label: str
    strategy: str
    params: dict = field(default_factory=dict)
    modes: tuple[str, ...] = ("close",)


STRATEGIES: tuple[Strategy, ...] = (
    Strategy(key="buy-and-hold", label="买入持有（分母）", strategy="buy-hold"),
    Strategy(
        key="dual-ma-20-60", label="双均线 20/60", strategy="dual-ma",
        params={"fast": 20, "slow": 60}, modes=("close", "next_open"),
    ),
    Strategy(
        key="dual-ma-60-120", label="双均线 60/120", strategy="dual-ma",
        params={"fast": 60, "slow": 120}, modes=("close", "next_open"),
    ),
    Strategy(key="dca-monthly", label="每月定投 1000 元", strategy="dca"),
    Strategy(key="grid-5pct", label="网格 5%", strategy="grid"),
    Strategy(
        key="trend-gate-20", label="20 日趋势闸门", strategy="trend-gate",
        params={"fast": 20}, modes=("close", "next_open"),
    ),
)


def _settings():
    from app.config import load_settings

    return load_settings()


def _median(values: list[float]) -> float | None:
    """忽略 None 的中位数；空列表返回 None（不能返回 0.0——那是"有值"的意思）。"""
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return None
    return round(statistics.median(clean), 6)


def _run_one(settings, strategy: Strategy, code: str, fill_mode: str, start: date, end: date):
    from app.analysis.backtest import run_backtest

    try:
        return run_backtest(
            settings,
            code=code,
            strategy=strategy.strategy,
            start=start,
            end=end,
            fill_mode=fill_mode,  # type: ignore[arg-type]
            **strategy.params,
        )
    except Exception as exc:  # noqa: BLE001 - 单条战法失败不该让整张表消失
        return exc


def build_panel(
    *,
    pool: tuple[str, ...] = POOL,
    start: date | None = None,
    end: date | None = None,
    strategies: tuple[Strategy, ...] = STRATEGIES,
) -> dict:
    """跑完整基准盘，返回可直接落盘的 dict。"""
    from app.analysis.holdout import DEV_END, TRAIN_START

    start = start or TRAIN_START
    end = end or DEV_END
    settings = _settings()

    rows: list[dict] = []
    failures: list[dict] = []
    for strategy in strategies:
        for mode in strategy.modes:
            for code in pool:
                result = _run_one(settings, strategy, code, mode, start, end)
                if isinstance(result, Exception) or result is None:
                    failures.append(
                        {
                            "strategy": strategy.key,
                            "fill_mode": mode,
                            "code": code,
                            "error": type(result).__name__ if isinstance(result, Exception) else "None",
                            "message": str(result)[:200] if isinstance(result, Exception) else "无结果（无历史数据）",
                        }
                    )
                    continue
                rows.append(
                    {
                        "strategy": strategy.key,
                        "label": strategy.label,
                        "fill_mode": mode,
                        "code": code,
                        "name": result.name,
                        "start": result.start.isoformat(),
                        "end": result.end.isoformat(),
                        "initial_cash": result.initial_cash,
                        "final_value": result.final_value,
                        "total_return": result.total_return,
                        "annual_return": result.annual_return,
                        "max_drawdown": result.max_drawdown,
                        "sharpe": result.sharpe,
                        "win_rate": result.win_rate,
                        "trade_count": result.trade_count,
                        "benchmark_return": result.benchmark_return,
                    }
                )

    summary: dict[str, dict] = {}
    for mode in ("close", "next_open"):
        mode_rows = [r for r in rows if r["fill_mode"] == mode]
        if not mode_rows:
            continue
        per_strategy: dict[str, dict] = {}
        for strategy in strategies:
            subset = [r for r in mode_rows if r["strategy"] == strategy.key]
            if not subset:
                continue
            item: dict = {
                "label": strategy.label,
                "n_codes": len(subset),
                "n_codes_requested": len(pool),
            }
            for key in METRIC_KEYS:
                item[key] = _median([r.get(key) for r in subset])
            per_strategy[strategy.key] = item
        # 池内所有战法的中位数（排除「买入持有」这条分母本身）：
        # 它回答的是"这个池子里，一条普通战法的典型战绩是多少"。
        typical_annual = _median(
            [r["annual_return"] for r in mode_rows if r["strategy"] != "buy-and-hold"]
        )
        typical_sharpe = _median(
            [r["sharpe"] for r in mode_rows if r["strategy"] != "buy-and-hold"]
        )
        typical_dd = _median(
            [r["max_drawdown"] for r in mode_rows if r["strategy"] != "buy-and-hold"]
        )
        summary[mode] = {
            "per_strategy": per_strategy,
            "typical": {
                "label": "池内战法中位数（不含买入持有）",
                "annual_return": typical_annual,
                "sharpe": typical_sharpe,
                "max_drawdown": typical_dd,
                "n_rows": len([r for r in mode_rows if r["strategy"] != "buy-and-hold"]),
            },
        }

    return {
        "schema_version": 1,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "pool": list(pool),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "note": (
            "公开战法基准盘：TRAIN+DEV 区间（不含 HOLDOUT），成本走 compute_fees，"
            "与模拟仓同一套参数。中位数跨标的中位数，不是平均。"
        ),
        "strategies": [
            {"key": s.key, "label": s.label, "strategy": s.strategy, "params": s.params, "modes": list(s.modes)}
            for s in strategies
        ],
        "rows": rows,
        "summary": summary,
        "failures": failures,
    }


def _fmt_pct(value) -> str:
    return "—" if value is None else f"{value * 100:+.2f}%"


def _fmt_num(value, digits: int = 3) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def print_panel(panel: dict) -> None:
    print("=" * 96)
    print(f"公开战法基准盘  {panel['start']} ~ {panel['end']}  池子 {len(panel['pool'])} 个 ETF")
    print("=" * 96)
    for mode, block in panel["summary"].items():
        print(f"\n【口径 {mode}】")
        print(f"{'战法':24s} {'年化':>9s} {'回撤':>9s} {'夏普':>8s} {'胜率':>8s} {'交易数':>7s} {'基准':>9s}")
        for _key, item in block["per_strategy"].items():
            print(
                f"{item['label']:24s} {_fmt_pct(item['annual_return']):>9s} "
                f"{_fmt_pct(item['max_drawdown']):>9s} {_fmt_num(item['sharpe']):>8s} "
                f"{_fmt_pct(item['win_rate']):>8s} {_fmt_num(item['trade_count'], 1):>7s} "
                f"{_fmt_pct(item['benchmark_return']):>9s}"
            )
        typical = block["typical"]
        print(
            f"{typical['label']:24s} {_fmt_pct(typical['annual_return']):>9s} "
            f"{_fmt_pct(typical['max_drawdown']):>9s} {_fmt_num(typical['sharpe']):>8s}"
            f"  （{typical['n_rows']} 条明细的中位数）"
        )
    if panel["failures"]:
        print(f"\n失败 {len(panel['failures'])} 条：")
        for item in panel["failures"][:10]:
            print(f"  {item['strategy']:20s} {item['code']} {item['fill_mode']:10s} {item['message']}")
    print("\n读法：任何策略的年化/夏普必须同时高于买入持有与池内中位数，才算有超额；")
    print("     仅仅「比 0 高」不构成理由——2020-2024 的 ETF 池子本身就是上涨的。")


def load_panel(path: Path = OUTPUT) -> dict | None:
    """读回已落盘的基准盘（不存在返回 None，调用方自己决定降级方式）。"""
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="公开战法基准盘")
    parser.add_argument("--quiet", action="store_true", help="只写文件，不打印明细")
    parser.add_argument("--out", default=str(OUTPUT), help="输出 JSON 路径")
    args = parser.parse_args()

    panel = build_panel()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(panel, ensure_ascii=False, indent=2), encoding="utf-8")
    if not args.quiet:
        print_panel(panel)
    print(f"\n已写入 {out}（{len(panel['rows'])} 条明细 / {len(panel['failures'])} 条失败）")
    return 0 if panel["rows"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
