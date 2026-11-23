"""前向纸面跟踪查询、补齐与对账 CLI。

用法::

    python scripts/paper_report.py                  # 台账状态（最后快照/落后天数/gap）
    python scripts/paper_report.py --catch-up       # 一键补齐（模拟仓结算 + 快照）
    python scripts/paper_report.py --reconcile      # 重算 1/5/20 个真实交易日
    python scripts/paper_report.py --leaderboard    # 前向赛马榜（Wilson 下界排名）
    python scripts/paper_report.py --date 2026-11-20
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAPER = ROOT / "data" / "paper"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _settings():
    import sys

    sys.path.insert(0, str(ROOT))
    from app.config import load_settings

    return load_settings()


def show_day(day: str) -> int:
    path = PAPER / f"{day}.jsonl"
    if not path.is_file():
        print(f"没有 {day} 的快照：{path}")
        return 2
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        print(
            f"{row['account_id']:16s} regime={row.get('regime')} "
            f"equity={row.get('equity')} 持仓={row.get('position_count')} "
            f"订单={len(row.get('orders') or [])} 跳过={len(row.get('skipped') or [])} "
            f"{'补记' if row.get('backfilled') else '实时'}"
        )
    return 0


def show_status() -> int:
    from app.analysis import paper_tracking

    try:
        info = paper_tracking.status(_settings())
    except Exception as exc:  # noqa: BLE001 - 数据库不可用时仍给出文件层信息
        manifest_path = PAPER / "_manifest.json"
        print(f"无法读取数据库（{type(exc).__name__}: {exc}）")
        if manifest_path.is_file():
            manifest = _load(manifest_path)
            print(f"文件层：已记录 {manifest['n_dates']} 个交易日，最新 {manifest['last_trade_date']}")
        return 1

    print("=" * 78)
    print(f"纸面起点        {info['paper_start']}")
    print(f"最后一条快照    {info['last_snapshot'] or '（尚无）'}")
    print(f"最新行情日      {info['latest_data_day'] or '（无行情）'}")
    print(f"落后交易日      {info['lag_trading_days']}")
    print(f"可补交易日      {len(info['fillable_days'])}")
    print(f"缺口交易日      {len(info['gaps'])}  {info['gaps']}")
    print(f"可结算到        {info.get('settle_horizon') or '（无）'}")
    if info.get("blocked_laggards"):
        print(f"拖住结算的标的  {info['blocked_laggards']}")
    print(f"已覆盖交易日    {info['covered_days']}")
    print(f"\n{info['note']}")
    print("\n入口：Web 的「模拟仓」页 -> 纸面台账卡片；或 `python scripts/paper_report.py --catch-up`")
    return 0


def show_reconcile() -> int:
    from app.analysis import paper_tracking

    recon = paper_tracking.reconcile(_settings())
    print(f"对账完成：{recon['n_records']} 条记录 -> {PAPER / 'reconciliation.json'}")
    print(f"{'观察期':6s} {'订单命中率':>10s} {'Wilson95':>20s} {'账户方向':>10s} {'补记条数':>8s}")
    for horizon, item in recon["summary"].items():
        orders = item["orders"]
        print(
            f"{horizon + '日':6s} "
            f"{(orders['hit_rate'] if orders['hit_rate'] is not None else float('nan')):>10.3f} "
            f"{str(orders['wilson95']):>20s} "
            f"{(item['accounts']['hit_rate'] if item['accounts']['hit_rate'] is not None else float('nan')):>10.3f} "
            f"{item.get('backfilled_records', 0):>8d}"
        )
    print("\n注意：补记（backfilled）不是当日实时冻结；观察期按真实交易日计算。")
    return 0


def catch_up() -> int:
    from app.analysis import paper_tracking

    result = paper_tracking.catch_up(_settings())
    print("=" * 78)
    print(f"补齐前落后 {result['lag_before']} 个交易日 -> 补齐后 {result['lag_after']}")
    print(f"本次补记交易日：{result['filled_days'] or '（无）'}")
    print(f"写入账户记录：{result['written']} 条")
    if result["gaps"]:
        print(f"缺行情、未补的交易日：{result['gaps']}")
    for item in result["sim"]:
        print(f"模拟仓：{item['accounts']} 个账户推进 {item['advanced_days']} 天")
    print(f"\n{result['note']}")
    return 0


def show_leaderboard(horizon: int) -> int:
    from app.analysis import paper_tracking

    board = paper_tracking.leaderboard(_settings(), horizon=horizon)
    print("=" * 96)
    print(
        f"前向赛马榜（观察期 {board['horizon']} 个交易日，"
        f"门槛 {board['min_orders']} 笔，Wilson 下界 ≥ {board['wilson_lower_bar']:.2f}）"
    )
    print("=" * 96)
    if not board["rows"]:
        print("尚无已判定订单：纸面台账还没有攒够前向样本（先跑 --catch-up）。")
        print(f"\n{board['note']}")
        return 0
    print(
        f"{'账户':16s} {'策略':22s} {'已判定':>6s} {'命中率':>8s} "
        f"{'Wilson下界':>11s} {'前向期望':>10s}  判定"
    )
    for row in board["rows"]:
        hit = "—" if row["hit_rate"] is None else f"{row['hit_rate']:.3f}"
        low = "—" if row["wilson_lower"] is None else f"{row['wilson_lower']:.3f}"
        exp = "—" if row["expectancy"] is None else f"{row['expectancy']:+.4%}"
        print(
            f"{row['account_id']:16s} {(row['strategy'] or '—')[:22]:22s} {row['n_judged']:>6d} "
            f"{hit:>8s} {low:>11s} {exp:>10s}  {row['verdict']}"
        )
        for reason in row["reasons"]:
            print(f"{'':66s}· {reason}")
    pooled = board["pooled_orders"]
    print(
        f"\n池子层面：命中率 {pooled.get('hit_rate')} / Wilson95 {pooled.get('wilson95')} "
        f"/ 未到期 {pooled.get('pending', 0)} 笔"
    )
    print(f"\n{board['note']}")
    print(f"榜单已写入 {PAPER / 'leaderboard.json'}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="前向纸面跟踪")
    parser.add_argument("--status", action="store_true", help="台账状态（默认）")
    parser.add_argument("--catch-up", action="store_true", help="一键补齐模拟仓与快照")
    parser.add_argument("--reconcile", action="store_true", help="重算前向结果")
    parser.add_argument("--leaderboard", action="store_true", help="按 Wilson 下界给账户排名（赛马榜）")
    parser.add_argument("--horizon", type=int, default=5, help="赛马榜观察期（交易日），默认 5")
    parser.add_argument("--date", default=None, help="查看某个交易日的快照")
    args = parser.parse_args()

    if args.date:
        return show_day(args.date)
    if args.catch_up:
        return catch_up()
    if args.reconcile:
        return show_reconcile()
    if args.leaderboard:
        return show_leaderboard(args.horizon)
    return show_status()


if __name__ == "__main__":
    raise SystemExit(main())
