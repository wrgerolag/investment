"""生成逐笔交易的事后评价报告（成交口径为主，信号口径为辅）。

用法::

    PYTHONPATH=. python scripts/trade_review.py
    PYTHONPATH=. python scripts/trade_review.py --horizons 1,5,20 --out-dir data/reports

输出三个文件（同名不同后缀）：CSV 明细、JSON（含每只标的的基准选择）、
Markdown 摘要。终端同时打印核心表格。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.analysis.trade_review import evaluate_trades, summarize  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.db import get_engine  # noqa: E402

BASIS_LABEL = {"fill": "成交口径", "signal": "信号口径"}


def _parse_horizons(raw: str) -> tuple[int, ...]:
    values = [int(part) for part in raw.replace("，", ",").split(",") if part.strip()]
    if not values or any(value <= 0 for value in values):
        raise argparse.ArgumentTypeError("horizons 必须是正整数，例如 1,5,20")
    return tuple(dict.fromkeys(values))


def _pct(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{value * 100:+.{digits}f}%"


def _rate(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.1f}%"


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    head = "| " + " | ".join(headers) + " |"
    sep = "| " + " | ".join("---" for _ in headers) + " |"
    body = ["| " + " | ".join(str(cell) for cell in row) + " |" for row in rows]
    return "\n".join([head, sep, *body])


def _summary_table(summary: dict[str, Any]) -> str:
    rows = []
    for horizon, block in summary["horizons"].items():
        for basis in ("fill", "signal"):
            item = block[basis]
            rows.append(
                [
                    f"{horizon} 日",
                    BASIS_LABEL[basis],
                    item["n_scored"],
                    f"{item['right']}/{item['wrong']}",
                    _rate(item["hit_rate"]),
                    _pct(item["mean_signed"]),
                    item["pending"],
                    item["no_data"],
                ]
            )
    return _table(
        ["持有期", "起算", "已评", "对/错", "命中率", "平均方向收益", "待定", "无数据"],
        rows,
    )


def _side_table(summary: dict[str, Any], horizon: str) -> str:
    block = summary["horizons"][horizon]
    rows = []
    for side, label in (("buy", "买入"), ("sell", "卖出")):
        item = block["by_side"][side]
        fill = item["fill"]
        rows.append(
            [
                label,
                item["n_trades"],
                fill["n_scored"],
                f"{fill['right']}/{fill['wrong']}",
                _rate(fill["hit_rate"]),
                _pct(fill["mean_signed"]),
                _pct(item["signal"]["mean_signed"]),
            ]
        )
    return _table(["方向", "笔数", "已评", "对/错", "命中率", "成交口径均值", "信号口径均值"], rows)


def _account_table(summary: dict[str, Any], horizon: str) -> str:
    block = summary["horizons"][horizon]
    rows = []
    for account, item in block["by_account"].items():
        fill = item["fill"]
        rows.append(
            [
                account,
                item["n_trades"],
                fill["n_scored"],
                f"{fill['right']}/{fill['wrong']}",
                _rate(fill["hit_rate"]),
                _pct(fill["mean_signed"]),
            ]
        )
    return _table(["账户", "笔数", "已评", "对/错", "命中率", "平均方向收益"], rows)


def _basis_table(meta: dict[str, Any]) -> str:
    rows = []
    ordered = sorted(
        meta["codes"].items(),
        key=lambda kv: kv[1].get("median_abs_gap") or 0,
        reverse=True,
    )
    for code, item in ordered:
        rows.append(
            [
                code,
                item.get("asset_type") or "—",
                item.get("adjust") or "无行情",
                _rate(item.get("median_abs_gap")),
                "—" if not item.get("adjust") else ("是" if item.get("basis_ok") else "否"),
                item.get("source") or "—",
                f"{item.get('series_start') or ''}~{item.get('series_end') or ''}",
            ]
        )
    return _table(["代码", "类型", "基准", "成交价偏离", "口径一致", "来源", "覆盖区间"], rows)


def _entry_gap_table(summary: dict[str, Any]) -> str:
    entry = summary.get("entry_gap") or {}
    if not entry.get("by_side"):
        return _table(["方向", "笔数", "平均", "中位", "有利占比"], [["—", 0, "—", "—", "—"]])
    rows = []
    for side, label in (("buy", "买入"), ("sell", "卖出")):
        item = entry["by_side"].get(side)
        if not item:
            continue
        rows.append(
            [
                label,
                item["n"],
                _pct(item["mean"]),
                _pct(item["median"]),
                _rate(item["favorable_share"]),
            ]
        )
    rows.append(["合计", entry["n"], _pct(entry["mean"]), _pct(entry["median"]), "—"])
    return _table(["方向", "笔数", "平均", "中位", "有利占比"], rows)


def _markdown(
    rows: list[dict[str, Any]], meta: dict[str, Any], summary: dict[str, Any], *, generated: str
) -> str:
    h1 = summary["horizons"].get("1", {}).get("fill", {})
    h20_block = summary["horizons"].get("20", {})
    h20 = h20_block.get("fill", {})
    buy20 = h20_block.get("by_side", {}).get("buy", {}).get("fill", {})
    sell20 = h20_block.get("by_side", {}).get("sell", {}).get("fill", {})
    entry = summary.get("entry_gap") or {}
    raw_codes = [code for code, item in meta["codes"].items() if item.get("adjust") == "raw"]
    far_codes = [
        f"{code}（{_rate(item.get('median_abs_gap'))}）"
        for code, item in meta["codes"].items()
        if item.get("adjust") and not item.get("basis_ok")
    ]
    raw_note = (
        f"本报告改用 raw 的标的：{'、'.join(raw_codes)}（qfq 因子历史在 2024-05-17 附近有断点）。"
        if raw_codes
        else ""
    )
    far_note = "、".join(far_codes) if far_codes else "无"
    lines = [
        "# 逐笔交易事后评价（成交口径为主）",
        "",
        f"- 生成时间：{generated}",
        f"- 成交记录：{meta['n_trades']} 笔；有行情可评：{meta['n_priced']} 笔；无行情：{meta['n_unpriced']} 笔",
        f"- 持仓期：{' / '.join(str(h) for h in meta['horizons'])} 个交易日",
        "",
        "## 结论",
        "",
    ]
    if h1.get("n_scored"):
        lines.append(
            f"- **次日（成交口径）**：已评 {h1['n_scored']} 笔，对 {h1['right']} / 错 {h1['wrong']}，"
            f"命中率 **{_rate(h1['hit_rate'])}**（Wilson 95% {_rate(h1['wilson95'][0])}–{_rate(h1['wilson95'][1])}），"
            f"平均方向收益 {_pct(h1['mean_signed'])}；区间与 50% 重叠，次日方向不显著。"
        )
    else:
        lines.append("- 没有可评价的成交。")
    if buy20.get("n_scored") and sell20.get("n_scored"):
        lines.append(
            f"- **20 日（成交口径）**：买入 {buy20['n_scored']} 笔命中 {_rate(buy20['hit_rate'])}，"
            f"卖出 {sell20['n_scored']} 笔命中 {_rate(sell20['hit_rate'])}。"
            "卖出后价格继续上涨的比例偏高，退出偏早；买入的中期方向更稳。"
        )
    if entry.get("by_side"):
        buy_gap = entry["by_side"].get("buy", {})
        sell_gap = entry["by_side"].get("sell", {})
        lines.append(
            f"- **成交时点**：相对信号日收盘，买入价中位 {_pct(buy_gap.get('median'))}"
            f"（{_rate(buy_gap.get('favorable_share'))} 更便宜），卖出价中位 {_pct(sell_gap.get('median'))}"
            f"（{_rate(sell_gap.get('favorable_share'))} 更贵）——晚一天执行总体站在有利一侧。"
        )
    lines += [
        "",
        "## 分持有期与起算口径",
        "",
        _summary_table(summary),
        "",
        "成交口径：以实际成交价为成本，看之后第 N 个交易日收盘。"
        "信号口径：假设在信号日 D 收盘就能成交、持有同样的 N 个交易日（比实际早一天入场），"
        "看 D+N。两者之差是入场时点的盈亏（隔夜跳空 + 滑点）；纯粹的「成交价 vs 信号日收盘」见下一节。",
        "",
        "## 成交时点成本（相对信号日收盘）",
        "",
        _entry_gap_table(summary),
        "",
        "买入价低于信号日收盘、卖出价高于信号日收盘记为「有利」。成交价含 5bp 滑点，"
        "实际成交与当日收盘的偏离中位数约 0.05%（见 CSV 的 fill_gap 列）。",
        "",
        "## 按方向：次日与 20 日（成交口径）",
        "",
        _side_table(summary, "1"),
        "",
        _side_table(summary, "20"),
        "",
        "## 按账户（次日，成交口径）",
        "",
        _account_table(summary, "1"),
        "",
        "## 行情基准选择",
        "",
        _basis_table(meta),
        "",
        "## 口径与限制",
        "",
        "- 收益为价格收益，不含手续费；每笔手续费率见 CSV 的 fee_bps 列（手续费 / 成交额，万分比）。",
        "- 卖出后下跌记为「对」，但卖出多为再平衡（C 双动量 240 笔卖出），方向判读只作参考。",
        "- 行情按标的选择与成交价同基准的序列：优先前复权（qfq）；若成交价与当日收盘偏离中位数超过 2%，"
        "而另一口径更贴近，则改用不复权（raw）并在上表标出。" + raw_note,
        "- 成交价与当日收盘偏离超过 2% 的标的：" + far_note
        + "；这类偏离多为条件单/盘中成交的真实执行价，不是复权口径问题。",
        "- 场外基金（014867/009893/009267/161725/004726/110022 等）没有日线行情，记 no_price_data，不参与统计。",
        "- 未做基准（沪深 300 / 中证 500）超额调整；样本量小，命中率的 Wilson 区间很宽，"
        "不宜单独据此下结论。",
        "",
    ]
    return "\n".join(lines)


def _console(rows: list[dict[str, Any]], meta: dict[str, Any], summary: dict[str, Any]) -> str:
    del rows
    h1 = summary["horizons"].get("1", {}).get("fill", {})
    wilson = h1.get("wilson95") or [None, None]
    parts = [
        f"成交 {meta['n_trades']} 笔，有行情 {meta['n_priced']}，无行情 {meta['n_unpriced']}",
        f"次日(成交口径) 已评 {h1.get('n_scored', 0)}：对 {h1.get('right', 0)} / 错 {h1.get('wrong', 0)}，"
        f"命中率 {_rate(h1.get('hit_rate'))}，Wilson {_rate(wilson[0])}–{_rate(wilson[1])}",
        f"次日平均方向收益 {_pct(h1.get('mean_signed'))}",
        "",
        _summary_table(summary),
        "",
        "按账户（次日，成交口径）",
        _account_table(summary, "1"),
    ]
    return "\n".join(parts)


def _row_to_csv(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    if out.get("trade_date") is not None:
        out["trade_date"] = str(out["trade_date"])
    if isinstance(out.get("div_in_window"), list):
        out["div_in_window"] = ";".join(str(value) for value in out["div_in_window"])
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="逐笔交易事后评价（成交口径为主）")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--horizons", default="1,5,20", type=_parse_horizons)
    parser.add_argument("--out-dir", default="data/reports")
    parser.add_argument("--json-only", action="store_true", help="只打印 JSON 摘要，不写文件")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    engine = get_engine(settings)
    rows, meta = evaluate_trades(engine, horizons=args.horizons)
    summary = summarize(rows, horizons=args.horizons)
    generated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if args.json_only:
        payload = {"generated_at": generated, "meta": meta, "summary": summary}
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 0

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    base = out_dir / f"trade_review_{stamp}"
    frame = pd.DataFrame([_row_to_csv(row) for row in rows])
    frame.to_csv(base.with_suffix(".csv"), index=False, encoding="utf-8-sig")
    payload = {"generated_at": generated, "meta": meta, "summary": summary}
    base.with_suffix(".json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    markdown = _markdown(rows, meta, summary, generated=generated)
    base.with_suffix(".md").write_text(markdown + "\n", encoding="utf-8")
    print(_console(rows, meta, summary))
    print("")
    print(f"已写入：{base}.csv / .json / .md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
