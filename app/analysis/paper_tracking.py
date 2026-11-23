"""前向纸面跟踪：每个交易日把模拟仓的决策与结果冻结成不可变快照。

为什么需要
----------
2023–2026 已被反复使用，不再是干净的样本外。唯一还能积累的证据是"从现在开始
往前走"。本模块只读数据库、只写 ``data/paper/``，不改任何生产表，也不影响
模拟仓本身的运行。

记录什么
--------
* 决策：账户、策略、市场状态、目标权重、订单、被拒原因、策略自述；
* 结果：当日权益、回撤、持仓（仅当日快照，补记日不伪造历史持仓）；
* 事后对账：1/5/20 个交易日后，账户权益与每笔订单标的的前向收益。

怎么判对错
----------
* 买入订单：前向收益 > 0 记为"对"，卖出订单：前向收益 < 0 记为"对"；
* 账户层面：权益前向收益符号与决策方向一致才算对；
* 未到观察期的记录标 ``pending``，不参与统计。

六个月后怎么用
--------------
``scripts/paper_report.py --reconcile`` 给出各观察期命中率与 Wilson 95% 区间，
与回测预期比较；若区间整体低于预期，按 U3 验收规则回滚对应策略。
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.config import adjust_for_asset

ROOT = Path(__file__).resolve().parents[2]
PAPER_DIR = ROOT / "data" / "paper"
SCHEMA_VERSION = 1

#: 纸面跟踪起点：必须晚于 holdout 终点（2026-10-15），否则又是在消费旧样本。
#: 取 11-18 是因为 11-19 的部分基金净值尚未披露，台账先从可结算日启动。
PAPER_START = date(2026, 11, 18)

HORIZONS = (1, 5, 20)


# ---------------------------------------------------------------------------
# 纯函数（可离线单测）
# ---------------------------------------------------------------------------


def wilson_interval(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """二项比例的 Wilson 置信区间；total=0 时返回 (0, 1)。"""
    if total <= 0:
        return (0.0, 1.0)
    phat = successes / total
    denom = 1 + z * z / total
    centre = (phat + z * z / (2 * total)) / denom
    half = z * math.sqrt(phat * (1 - phat) / total + z * z / (4 * total * total)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def judge_order(forward_return: float | None, side: str, *, status: str = "ok") -> str:
    """订单对错：买入看涨、卖出看跌；未到观察期返回 pending。

    ``status="no_data"`` 表示标的在观察期内**根本取不到价格**（基金没有净值，
    或该代码没有对应类型的行情）。必须与"未到观察期"分开记：
    * pending  = 时间还没走到，等下次对账；
    * no_data  = 数据缺失，需要补数据，不能默默混进 pending 当无事发生。
    """
    if forward_return is None:
        return "no_data" if status == "no_data" else "pending"
    side = (side or "").lower()
    if side in {"buy", "b", "买入"}:
        return "right" if forward_return > 0 else "wrong"
    if side in {"sell", "s", "卖出"}:
        return "right" if forward_return < 0 else "wrong"
    return "unscored"


def write_snapshot_rows(
    trade_date: date, rows: Iterable[dict[str, Any]], out_dir: Path = PAPER_DIR, *, force: bool = False
) -> dict[str, Any]:
    """把某一天的账户快照写成 ``YYYY-MM-DD.jsonl``（幂等：同日只补缺账户）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{trade_date.isoformat()}.jsonl"
    existing: dict[str, dict[str, Any]] = {}
    if path.is_file() and not force:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                item = json.loads(line)
                existing[str(item.get("account_id"))] = item
    written = 0
    for row in rows:
        account = str(row.get("account_id"))
        if account in existing and not force:
            continue
        existing[account] = row
        written += 1
    payload = "\n".join(
        json.dumps(existing[key], ensure_ascii=False, default=str)
        for key in sorted(existing)
    )
    path.write_text(payload + ("\n" if payload else ""), encoding="utf-8")
    return {"path": str(path), "written": written, "total": len(existing)}


def update_manifest(out_dir: Path = PAPER_DIR) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    files = sorted(p.stem for p in out_dir.glob("*.jsonl"))
    rows = 0
    for name in files:
        rows += len([ln for ln in (out_dir / f"{name}.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()])
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "paper_start": PAPER_START.isoformat(),
        "dates": files,
        "n_dates": len(files),
        "n_rows": rows,
        "last_trade_date": files[-1] if files else None,
        "note": "只追加；同日补记不覆盖已有账户记录。",
    }
    (out_dir / "_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


# ---------------------------------------------------------------------------
# 数据库快照
# ---------------------------------------------------------------------------


def _parse_json(text: Any) -> Any:
    if not text:
        return []
    try:
        return json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return []


def collect_snapshots(
    settings: Any, *, start: date | None = None, end: date | None = None
) -> list[dict[str, Any]]:
    """从 sim_decision / sim_equity / sim_position 组装逐日快照。"""
    from sqlalchemy import text

    from app.db import get_engine, read_df

    start = start or PAPER_START
    end = end or date.today()
    engine = get_engine(settings)

    decisions = read_df(
        text(
            """
            SELECT d.account_id, d.trade_date, d.regime, d.target_json, d.orders_json,
                   d.skipped_json, d.equity, d.drawdown, d.notes,
                   e.cash, e.market_value, e.position_count
            FROM sim_decision d
            LEFT JOIN sim_equity e
              ON e.account_id = d.account_id AND e.trade_date = d.trade_date
            WHERE d.trade_date BETWEEN :start AND :end
            ORDER BY d.trade_date, d.account_id
            """
        ),
        {"start": start, "end": end},
        engine=engine,
        parse_dates=["trade_date"],
    )
    if decisions.empty:
        return []

    strategies = {a.id: a.strategy for a in settings.simulation.accounts}
    positions = read_df(
        text(
            """
            SELECT account_id, code, name, asset_type, shares, sellable, cost_price
            FROM sim_position WHERE shares > 0
            ORDER BY account_id, code
            """
        ),
        engine=engine,
    )
    by_account: dict[str, list[dict[str, Any]]] = {}
    for record in positions.to_dict("records"):
        by_account.setdefault(str(record["account_id"]), []).append(
            {
                "code": str(record["code"]),
                "name": record.get("name"),
                "asset_type": record.get("asset_type"),
                "shares": float(record["shares"]),
                "sellable": float(record.get("sellable") or 0),
                "cost_price": float(record.get("cost_price") or 0),
            }
        )

    today = date.today()
    out: list[dict[str, Any]] = []
    for record in decisions.to_dict("records"):
        trade_date = record["trade_date"]
        trade_day = trade_date.date() if hasattr(trade_date, "date") else trade_date
        same_day = trade_day == today
        out.append(
            {
                "schema_version": SCHEMA_VERSION,
                "trade_date": trade_day.isoformat(),
                "account_id": str(record["account_id"]),
                "strategy": strategies.get(str(record["account_id"])),
                "regime": record.get("regime"),
                "targets": _parse_json(record.get("target_json")),
                "orders": _parse_json(record.get("orders_json")),
                "skipped": _parse_json(record.get("skipped_json")),
                "equity": None if record.get("equity") is None else float(record["equity"]),
                "cash": None if record.get("cash") is None else float(record["cash"]),
                "market_value": None
                if record.get("market_value") is None
                else float(record["market_value"]),
                "position_count": None
                if record.get("position_count") is None
                else int(record["position_count"]),
                "drawdown": None if record.get("drawdown") is None else float(record["drawdown"]),
                "notes": record.get("notes"),
                "positions": by_account.get(str(record["account_id"])) if same_day else None,
                "positions_note": "" if same_day else "补记：未保存当日持仓，避免伪造历史",
                "backfilled": not same_day,
                "fill_mode": "realtime" if same_day else "backfill",
                "recorded_at": datetime.now().isoformat(timespec="seconds"),
            }
        )
    return out


def snapshot(
    settings: Any, *, start: date | None = None, end: date | None = None, force: bool = False
) -> dict[str, Any]:
    """把缺失交易日的快照补齐；可被调度器反复调用。"""
    rows = collect_snapshots(settings, start=start, end=end)
    grouped: dict[date, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(date.fromisoformat(row["trade_date"]), []).append(row)
    written = 0
    for trade_day, items in sorted(grouped.items()):
        result = write_snapshot_rows(trade_day, items, PAPER_DIR, force=force)
        written += result["written"]
    manifest = update_manifest(PAPER_DIR)
    return {"written": written, "manifest": manifest}


# ---------------------------------------------------------------------------
# 落后检测与开机补齐（不依赖程序常驻）
# ---------------------------------------------------------------------------


def _snapshot_dates(out_dir: Path = PAPER_DIR) -> list[date]:
    days: list[date] = []
    for path in sorted(out_dir.glob("*.jsonl")):
        try:
            days.append(date.fromisoformat(path.stem))
        except ValueError:
            continue
    return sorted(days)


def _latest_data_day(settings: Any, end: date | None = None) -> date | None:
    """库里最新的日线日期（不晚于 end）；没有数据返回 None。"""
    from sqlalchemy import text

    from app.db import get_engine, read_df

    frame = read_df(
        text("SELECT max(trade_date) AS latest FROM daily_bars WHERE trade_date <= :end"),
        {"end": end or date.today()},
        engine=get_engine(settings),
    )
    if frame.empty:
        return None
    value = frame.iloc[0]["latest"]
    if value is None or value != value:  # None / NaT
        return None
    return value.date() if hasattr(value, "date") else value


def _calendar_days(settings: Any, start: date, end: date) -> list[date]:
    """[start, end] 的真实交易日；日历不可用时退化为工作日。"""
    from app.data.calendar import get_calendar, trading_days_between
    from app.db import get_engine

    try:
        calendar = get_calendar(get_engine(settings), start=start, end=end, persist=False)
        return trading_days_between(start, end, calendar=calendar)
    except Exception:  # noqa: BLE001 - 日历取不到不应阻断补齐
        return trading_days_between(start, end)


def _bar_days(settings: Any, start: date, end: date) -> set[date]:
    from sqlalchemy import text

    from app.db import get_engine, read_df

    frame = read_df(
        text(
            """
            SELECT DISTINCT trade_date FROM daily_bars
            WHERE trade_date BETWEEN :start AND :end
            """
        ),
        {"start": start, "end": end},
        engine=get_engine(settings),
    )
    out: set[date] = set()
    for value in frame["trade_date"].tolist() if "trade_date" in frame.columns else []:
        out.add(value.date() if hasattr(value, "date") else value)
    return out


def _settle_info(settings: Any, days: list[date]) -> dict[str, Any]:
    """这批交易日里，模拟仓最后能结算到哪一天（与推进引擎同一判据）。

    只看"某天有任意行情"会高估可补日：一只场外基金净值滞后，整批都结不了。
    """
    if not days:
        return {"horizon": None, "laggards": "", "source": "empty"}
    try:
        from app.sim.runner import SimRunner

        info = SimRunner(settings).settle_horizon(days, start=days[0], end=days[-1])
        return {**info, "source": "engine"}
    except Exception as exc:  # noqa: BLE001 - 引擎不可用时退化，但要标明来源
        bars = _bar_days(settings, days[0], days[-1])
        horizon = max((d for d in days if d in bars), default=None)
        return {
            "horizon": horizon,
            "laggards": f"引擎不可用：{type(exc).__name__}: {exc}",
            "source": "bars_fallback",
        }


def status(settings: Any, *, end: date | None = None) -> dict[str, Any]:
    """台账状态：最后一条快照、落后交易日、可补日、gap 日。"""
    covered = _snapshot_dates()
    latest_data = _latest_data_day(settings, end)
    last_snapshot = covered[-1] if covered else None

    if latest_data is None:
        return {
            "paper_start": PAPER_START.isoformat(),
            "last_snapshot": None if last_snapshot is None else last_snapshot.isoformat(),
            "latest_data_day": None,
            "lag_trading_days": 0,
            "pending_trading_days": 0,
            "fillable_days": [],
            "gaps": [],
            "covered_days": len(covered),
            "note": "库里没有可用行情，无法判定落后",
        }

    start = (last_snapshot + timedelta(days=1)) if last_snapshot else PAPER_START
    pending = _calendar_days(settings, start, latest_data) if latest_data >= start else []
    covered_set = set(covered)
    settle = _settle_info(settings, pending)
    horizon = settle["horizon"]
    gaps = [
        d for d in pending
        if d not in covered_set and (horizon is None or d > horizon)
    ]
    fillable = [
        d for d in pending
        if d not in covered_set and horizon is not None and d <= horizon
    ]

    return {
        "paper_start": PAPER_START.isoformat(),
        "last_snapshot": None if last_snapshot is None else last_snapshot.isoformat(),
        "latest_data_day": latest_data.isoformat(),
        "lag_trading_days": len(pending),
        "pending_trading_days": len(pending),
        "fillable_days": [d.isoformat() for d in fillable],
        "gaps": [d.isoformat() for d in gaps],
        "settle_horizon": None
        if (horizon or settle.get("raw_horizon")) is None
        else (horizon or settle.get("raw_horizon")).isoformat(),
        "blocked_laggards": settle.get("laggards") or "",
        "settle_source": settle.get("source"),
        "covered_days": len(covered),
        "note": (
            "gap 是交易日但模拟仓结算不到该日（有标的缺行情），按规则不补、"
            "不拿后一日硬填；先补齐行情再重跑。"
        ),
    }


def catch_up(
    settings: Any,
    *,
    replay_sim: bool = True,
    force: bool = True,
    end: date | None = None,
) -> dict[str, Any]:
    """开机/一键补齐：按交易日顺序重放模拟仓结算，再补快照。

    * 依赖当日已入库行情；缺行情的交易日不推进，只在 ``gaps`` 里标出；
    * 幂等：模拟仓按水位补跑，快照按日期文件去重，重复执行不产生重复记录；
    * ``force=True`` 允许突破 ``max_catchup_days``，这是"开机追平"的预期行为。
    """
    before_dates = set(_snapshot_dates())
    before = status(settings, end=end)

    sim_runs: list[dict[str, Any]] = []
    if replay_sim:
        from app.sim.runner import SimRunner

        for _ in range(3):
            try:
                report = SimRunner(settings).run_incremental(force=force)
            except Exception as exc:  # noqa: BLE001 - 结算失败仍要把已有决策记下来
                sim_runs.append({"error": f"{type(exc).__name__}: {exc}"})
                break
            advanced = sum(int(item.get("days") or 0) for item in report.reports)
            sim_runs.append(
                {
                    "accounts": len(report.reports),
                    "advanced_days": advanced,
                    "notes": list(report.notes),
                }
            )
            if advanced == 0:
                break

    latest = _latest_data_day(settings, end)
    written = 0
    if latest is not None:
        written = snapshot(settings, start=PAPER_START, end=latest)["written"]

    after = status(settings, end=end)
    filled = sorted(set(_snapshot_dates()) - before_dates)
    return {
        "lag_before": before["lag_trading_days"],
        "lag_after": after["lag_trading_days"],
        "filled_days": [d.isoformat() for d in filled],
        "written": written,
        "gaps": after["gaps"],
        "sim": sim_runs,
        "after": after,
        "note": (
            "补记记录带 backfilled=True，不代表当日实时冻结；"
            "对账仍按真实交易日计算。"
        ),
    }


# ---------------------------------------------------------------------------
# 事后对账
# ---------------------------------------------------------------------------


def _load_snapshots() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in sorted(PAPER_DIR.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def _forward_return(series: list[tuple[date, float]], index: int, horizon: int) -> float | None:
    if index + horizon >= len(series):
        return None
    now = series[index][1]
    later = series[index + horizon][1]
    if not now:
        return None
    return later / now - 1.0


def _account_forward(
    calendar: list[date],
    day_index: dict[date, int],
    equity_by_day: dict[date, float],
    trade_day: date,
    horizon: int,
) -> float | None:
    """账户在**第 horizon 个真实交易日**的前向收益；缺快照返回 None。

    补记只改变写入时间，不改变交易日的先后，因此这里只认交易日历。
    """
    index = day_index.get(trade_day)
    if index is None or index + horizon >= len(calendar):
        return None
    later_day = calendar[index + horizon]
    if trade_day not in equity_by_day or later_day not in equity_by_day:
        return None
    return equity_by_day[later_day] / equity_by_day[trade_day] - 1.0


def reconcile(settings: Any, *, horizons: Iterable[int] = HORIZONS) -> dict[str, Any]:
    """计算各观察期的命中率；未到期的记录标 pending。"""
    from sqlalchemy import text

    from app.db import get_engine, read_df

    rows = _load_snapshots()
    by_account: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_account.setdefault(row["account_id"], []).append(row)
    for items in by_account.values():
        items.sort(key=lambda r: r["trade_date"])

    engine = get_engine(settings)
    price_cache: dict[str, dict[date, float]] = {}
    # 观察期必须按**真实交易日**推进：补记只改变写入时间，不能把 20 个交易日
    # 缩成 20 条快照（中间有 gap 时两者不同）。
    snapshot_days = sorted({date.fromisoformat(r["trade_date"]) for r in rows})
    calendar = _calendar_days(settings, PAPER_START, snapshot_days[-1]) if snapshot_days else []
    day_index = {d: i for i, d in enumerate(calendar)}
    stats: dict[int, dict[str, Any]] = {
        h: {"orders": {"right": 0, "wrong": 0, "pending": 0, "no_data": 0, "unscored": 0},
            "accounts": {"right": 0, "wrong": 0, "pending": 0},
            "backfilled_records": 0}
        for h in horizons
    }
    details: list[dict[str, Any]] = []
    asset_of: dict[str, str] = {}

    for account, items in by_account.items():
        equity_by_day = {
            date.fromisoformat(r["trade_date"]): float(r["equity"])
            for r in items
            if r.get("equity") is not None
        }
        for row in items:
            trade_day = date.fromisoformat(row["trade_date"])
            is_backfilled = bool(row.get("backfilled"))
            for horizon in horizons:
                account_fwd = _account_forward(calendar, day_index, equity_by_day, trade_day, horizon)
                account_judgement = (
                    "pending"
                    if account_fwd is None
                    else ("right" if account_fwd > 0 else "wrong")
                )
                stats[horizon]["accounts"][account_judgement] += 1
                stats[horizon]["backfilled_records"] += int(is_backfilled)

                for order in row.get("orders") or []:
                    if not isinstance(order, dict):
                        continue
                    code = str(order.get("code") or "")
                    side = str(order.get("side") or "")
                    # 订单必须按**自身资产类型**取价：同码可能既是股票又是基金
                    # （000411/000960/000016），只看 code 会把股票日线当基金净值。
                    asset_type = str(order.get("asset_type") or "")
                    if not asset_type and code:
                        if code not in asset_of:
                            from app.analysis.prices import resolve_asset_type

                            asset_of[code] = resolve_asset_type(settings, code)
                        asset_type = asset_of[code]
                    fwd, fwd_status = _order_forward_return(
                        engine, read_df, text, price_cache, code, trade_day, horizon,
                        asset_type or "stock",
                    )
                    judgement = judge_order(fwd, side, status=fwd_status)
                    stats[horizon]["orders"][judgement] += 1
                    details.append(
                        {
                            "account_id": account,
                            "trade_date": row["trade_date"],
                            "horizon": horizon,
                            "kind": "order",
                            "code": code,
                            "asset_type": asset_type or "stock",
                            "side": side,
                            "forward_return": None if fwd is None else round(fwd, 6),
                            "judgement": judgement,
                            "backfilled": is_backfilled,
                        }
                    )
                details.append(
                    {
                        "account_id": account,
                        "trade_date": row["trade_date"],
                        "horizon": horizon,
                        "kind": "account",
                        "forward_return": None if account_fwd is None else round(account_fwd, 6),
                        "judgement": account_judgement,
                        "backfilled": is_backfilled,
                    }
                )

    summary = {}
    for horizon, bucket in stats.items():
        order_total = bucket["orders"]["right"] + bucket["orders"]["wrong"]
        account_total = bucket["accounts"]["right"] + bucket["accounts"]["wrong"]
        summary[str(horizon)] = {
            "orders": {
                **bucket["orders"],
                "hit_rate": round(bucket["orders"]["right"] / order_total, 4) if order_total else None,
                "wilson95": [
                    round(x, 4) for x in wilson_interval(bucket["orders"]["right"], order_total)
                ],
            },
            "accounts": {
                **bucket["accounts"],
                "hit_rate": round(bucket["accounts"]["right"] / account_total, 4)
                if account_total
                else None,
                "wilson95": [
                    round(x, 4)
                    for x in wilson_interval(bucket["accounts"]["right"], account_total)
                ],
            },
            "backfilled_records": bucket["backfilled_records"],
            "trading_day_basis": True,
        }

    result = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "paper_start": PAPER_START.isoformat(),
        "n_dates": len({r["trade_date"] for r in rows}),
        "n_records": len(rows),
        "summary": summary,
        "details": details,
        "note": (
            "hit_rate 只在已到期样本上计算；pending 不计入分母。"
            "观察期按真实交易日推进，不受补记时间影响。"
            "backfilled=True 的记录是事后按历史行情补记，不是当日实时冻结。"
        ),
    }
    PAPER_DIR.mkdir(parents=True, exist_ok=True)
    (PAPER_DIR / "reconciliation.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


#: 前向赛马榜的门槛。写死在这里而不是散落在脚本里：
#: 30 笔是 Wilson 95% 下界能脱离 0.5 的最小量级附近（n=30、命中 20/30 时下界≈0.49），
#: 样本更少时"排名"只是噪声，不该被当成晋级依据。
MIN_ORDERS_FOR_RANK = 30
#: Wilson 95% 下界必须站上 0.5，否则连"比掷硬币好"都无法在统计上声称。
MIN_WILSON_LOWER = 0.5


def _signed_edge(side: str, forward_return: float | None) -> float | None:
    """把「买入看涨 / 卖出看跌」折成同向收益，便于跨方向加总。

    卖出信号的正确方向是跌，所以收益取负；这样每一笔都变成
    「按这个信号交易，前向 horizon 个交易日赚了多少」。
    """
    if forward_return is None:
        return None
    text = (side or "").strip().lower()
    if text in {"sell", "s", "卖出"}:
        return -float(forward_return)
    return float(forward_return)


def leaderboard(
    settings: Any,
    *,
    horizon: int = 5,
    min_orders: int = MIN_ORDERS_FOR_RANK,
    recon: dict | None = None,
    path: Path | None = None,
) -> dict:
    """前向赛马榜：按 Wilson 下界给账户（=策略）排序，并给出「不建议晋级」判定。

    为什么不用命中率直接排名
    ------------------------
    命中率是**原始比例**，样本 3 笔 3 中（100%）会排在 200 笔 130 中（65%）前面。
    排名必须按 Wilson 95% **下界**：它同时惩罚"点估计高"和"样本少"，
    是这个数据量下唯一说得过去的排序键。

    为什么不直接晋级
    ----------------
    赛马榜只是**预筛**：下界站上 0.5 只说明"可能比随机好"，离"可上线"还差
    多重检验校正。晋级仍必须走 `app.analysis.admission`（ACCEPT_DSR=0.95），
    且样本外只评估一次。榜单不改变这条硬规则，只决定"谁值得提交评审"。

    Args:
        horizon: 前向观察期（交易日），默认 5。
        min_orders: 进入排名所需的最少已判定订单数。
        recon: 复用已有对账结果（避免重复计算）；None 时现场跑 `reconcile`。
        path: 榜单落盘路径；默认 ``data/paper/leaderboard.json``。

    Returns:
        含 rows（按 Wilson 下界降序）、口径与说明的 dict。
    """
    recon = recon or reconcile(settings, horizons=(int(horizon),))
    summary = (recon.get("summary") or {}).get(str(horizon), {})
    details = recon.get("details") or []

    strategies = {
        str(account.id): str(getattr(account, "strategy", "") or "")
        for account in getattr(getattr(settings, "simulation", None), "accounts", []) or []
    }

    orders_by_account: dict[str, list[dict]] = {}
    accounts_with_rows: dict[str, dict] = {}
    for item in details:
        if int(item.get("horizon") or 0) != int(horizon):
            continue
        account_id = str(item.get("account_id") or "")
        if not account_id:
            continue
        if item.get("kind") == "order":
            orders_by_account.setdefault(account_id, []).append(item)
        elif item.get("kind") == "account":
            accounts_with_rows.setdefault(account_id, item)

    rows: list[dict] = []
    for account_id in sorted(set(orders_by_account) | set(accounts_with_rows)):
        orders = orders_by_account.get(account_id, [])
        judged = [o for o in orders if o.get("judgement") in {"right", "wrong"}]
        right = sum(1 for o in judged if o.get("judgement") == "right")
        n = len(judged)
        low, high = wilson_interval(right, n)
        edges = [e for e in (_signed_edge(o.get("side", ""), o.get("forward_return")) for o in judged) if e is not None]
        expectancy = round(sum(edges) / len(edges), 6) if edges else None
        hit_rate = round(right / n, 4) if n else None

        reasons: list[str] = []
        if n < min_orders:
            reasons.append(f"样本不足：已判定 {n} 笔 < 门槛 {min_orders} 笔")
        if n and low < MIN_WILSON_LOWER:
            reasons.append(
                f"Wilson95 下界 {low:.3f} < {MIN_WILSON_LOWER:.2f}：无法声称优于随机"
            )
        if expectancy is not None and expectancy <= 0:
            reasons.append(f"前向期望 {expectancy:+.4%} ≤ 0：按该方向交易不赚钱")

        if reasons:
            verdict = "不建议晋级"
        else:
            verdict = "可提交 admission 评审"
        rows.append(
            {
                "account_id": account_id,
                "strategy": strategies.get(account_id, ""),
                "n_orders": len(orders),
                "n_judged": n,
                "n_right": right,
                "n_pending": sum(1 for o in orders if o.get("judgement") == "pending"),
                "n_no_data": sum(1 for o in orders if o.get("judgement") == "no_data"),
                "hit_rate": hit_rate,
                "wilson_lower": round(low, 4) if n else None,
                "wilson_upper": round(high, 4) if n else None,
                "expectancy": expectancy,
                "account_judgement": (accounts_with_rows.get(account_id) or {}).get("judgement"),
                "verdict": verdict,
                "reasons": reasons,
            }
        )

    rows.sort(
        key=lambda r: (
            -(r["wilson_lower"] if r["wilson_lower"] is not None else -1.0),
            -(r["n_judged"] or 0),
        )
    )

    result = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "paper_start": PAPER_START.isoformat(),
        "horizon": int(horizon),
        "min_orders": int(min_orders),
        "wilson_lower_bar": MIN_WILSON_LOWER,
        "n_accounts": len(rows),
        "n_ranked": sum(1 for r in rows if r["verdict"] != "不建议晋级"),
        "pooled_orders": summary.get("orders") or {},
        "rows": rows,
        "note": (
            "按 Wilson 95% 下界排序（不是命中率），样本不足/下界<0.5/前向期望≤0 一律"
            "「不建议晋级」。榜单只是预筛：晋级仍必须通过 admission（ACCEPT_DSR=0.95），"
            "且样本外只评估一次。"
        ),
    }
    target = path or (PAPER_DIR / "leaderboard.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def _order_forward_return(
    engine: Any,
    read_df: Any,
    text: Any,
    cache: dict[str, dict[date, float]],
    code: str,
    trade_day: date,
    horizon: int,
    asset_type: str = "stock",
) -> tuple[float | None, str]:
    """订单标的在 horizon 个交易日后的收益。

    返回 ``(收益, 状态)``，状态区分：
    * ``ok``       —— 算出了收益；
    * ``pending``  —— 交易日存在，但后面还没攒够 horizon 个交易日；
    * ``no_data``  —— 该标的/该类型在库里没有价格（例如基金缺净值），
                      必须显式暴露，不能继续默默 pending。

    **基金必须读 `fund_nav`**：`000411`/`000960`/`000016` 这类代码在
    `daily_bars` 里是**同码股票**，按 `code + qfq` 取会算出股票的前向收益，
    把基金订单判成"对/错"——错价比缺失更危险。
    """
    if not code:
        return None, "no_data"
    key = f"{asset_type}:{code}"
    if key not in cache:
        if asset_type == "fund":
            frame = read_df(
                text(
                    """
                    SELECT nav_date AS trade_date, unit_nav AS close FROM fund_nav
                    WHERE code = :code AND unit_nav IS NOT NULL
                    ORDER BY nav_date
                    """
                ),
                {"code": code},
                engine=engine,
                parse_dates=["trade_date"],
            )
        else:
            adjust = adjust_for_asset(asset_type, "qfq")
            frame = read_df(
                text(
                    """
                    SELECT trade_date, close FROM daily_bars
                    WHERE code = :code AND asset_type = :asset_type
                      AND adjust = :adjust
                    ORDER BY trade_date
                    """
                ),
                {"code": code, "asset_type": asset_type, "adjust": adjust},
                engine=engine,
                parse_dates=["trade_date"],
            )
        cache[key] = {
            (r["trade_date"].date() if hasattr(r["trade_date"], "date") else r["trade_date"]): float(r["close"])
            for r in frame.to_dict("records")
            if r.get("close") is not None
        }
    series = sorted(cache[key].items())
    if not series or trade_day not in cache[key]:
        return None, "no_data"
    dates = [d for d, _ in series]
    index = dates.index(trade_day)
    if index + horizon >= len(series):
        return None, "pending"
    value = _forward_return(series, index, horizon)
    if value is None:
        return None, "no_data"
    return value, "ok"
