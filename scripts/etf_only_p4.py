"""ETF-only P4：universe / instruments 重标 + F 账户场外持仓折现金。

背景（docs/design/etf-only-migration.md §14.6）：场外基金已于 2026-11-23 停用，
但库里还留着三类历史残留，必须在 P5 删表之前处置：

1. universe 里 2,786 行 asset_type="fund" 其实有日线——它们的真实身份是 ETF
   （另有 1,091 行是「基金份额与股票 6 位代码重码」，不能当 ETF）。
2. instruments 里 79 行 fund，包括 3 行与股票重码（000016/000411/000960）。
   主键是 (code, asset_type)，所以删 fund 行不会动到同码股票。
3. F 账户还持有 3 只场外基金（2026-11-16 买入）。按用户 2026-11-23 选定的
   方案 A：按最后净值折现金，赎回费按 broker 的短期费率口径扣（持有 < 30 天
   = 0.005），并把每笔折现写成一条 sell 成交，账本可回溯。

默认 dry-run，只打印计划与将影响的金额；--apply 才写库，写库前先把 universe /
instruments / sim_position / sim_account / sim_trade / fund_nav 导成 CSV 存到
data/backups/。整个写库过程在一个事务里，失败全回滚。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import load_settings  # noqa: E402
from app.db import get_engine  # noqa: E402

BACKUP_DIR = ROOT / "data" / "backups"


def _scalar(conn, sql: str) -> int:
    return int(conn.exec_driver_sql(sql).scalar() or 0)


def _fund_codes_with_etf_bars(conn) -> list[str]:
    rows = conn.exec_driver_sql(
        # 只统计「真正能被重标」的行：有些 fund 行旁边已经有一条同 code 的 etf 行，
        # 直接 update 会撞 uq_universe_code_type(code, asset_type)，那些行只需删除。
        "select distinct u.code from universe u "
        "where u.asset_type = 'fund' "
        "and exists (select 1 from daily_bars d where d.code = u.code and d.asset_type = 'etf') "
        "and not exists (select 1 from universe v where v.code = u.code and v.asset_type = 'etf') "
        "order by u.code"
    ).fetchall()
    return [row[0] for row in rows]


def _fund_positions(conn) -> list[dict]:
    rows = conn.exec_driver_sql(
        "select account_id, code, name, shares, cost_price, open_date "
        "from sim_position where asset_type = 'fund' order by account_id, code"
    ).fetchall()
    return [
        {
            "account_id": row[0],
            "code": row[1],
            "name": row[2],
            "shares": Decimal(row[3]),
            "cost_price": Decimal(row[4]),
            "open_date": row[5],
        }
        for row in rows
    ]


def _last_nav(conn, code: str) -> tuple[date, Decimal] | None:
    row = conn.exec_driver_sql(
        "select nav_date, unit_nav from fund_nav where code = %s order by nav_date desc limit 1",
        (code,),
    ).fetchone()
    if not row:
        return None
    return row[0], Decimal(row[1])


def _plan(conn, settings) -> dict:
    fee_rate = Decimal(str(settings.trading.fund_redemption_rate))
    free_days = int(settings.trading.fund_redemption_free_days)
    positions = _fund_positions(conn)
    asof_row = conn.exec_driver_sql("select max(nav_date) from fund_nav").fetchone()
    asof = asof_row[0] if asof_row else None
    liquidations: list[dict] = []
    for pos in positions:
        nav = _last_nav(conn, pos["code"])
        if nav is None:
            raise SystemExit(f"持仓 {pos['code']} 没有净值，无法折现：先确认 fund_nav 有数据")
        nav_date, unit_nav = nav
        held_days = (nav_date - pos["open_date"]).days
        rate = Decimal("0") if held_days >= free_days else fee_rate
        amount = (pos["shares"] * unit_nav).quantize(Decimal("0.01"))
        fee = (amount * rate).quantize(Decimal("0.01"))
        cost = (pos["shares"] * pos["cost_price"]).quantize(Decimal("0.01"))
        liquidations.append(
            {
                **{k: (str(v) if isinstance(v, Decimal) else v) for k, v in pos.items()},
                "nav_date": nav_date.isoformat(),
                "unit_nav": str(unit_nav),
                "held_days": held_days,
                "fee_rate": str(rate),
                "amount": str(amount),
                "fee": str(fee),
                "net": str(amount - fee),
                "cost": str(cost),
                "pnl": str(amount - fee - cost),
            }
        )
    total_net = sum((Decimal(item["net"]) for item in liquidations), Decimal("0"))
    account: dict | None = None
    if liquidations:
        account_id = liquidations[0]["account_id"]
        row = conn.exec_driver_sql(
            "select id, cash, equity, peak_equity from sim_account where id = %s", (account_id,)
        ).fetchone()
        if row is None:
            raise SystemExit(f"账户 {account_id} 在 sim_account 里不存在")
        account = {"id": row[0], "cash": str(row[1]), "equity": str(row[2]), "peak_equity": str(row[3])}
    return {
        "asof": asof.isoformat() if asof else None,
        "fund_universe_rows": _scalar(conn, "select count(*) from universe where asset_type = 'fund'"),
        "retag_codes": len(_fund_codes_with_etf_bars(conn)),
        "fund_instrument_rows": _scalar(conn, "select count(*) from instruments where asset_type = 'fund'"),
        "liquidations": liquidations,
        "total_net": str(total_net),
        "account": account,
    }


def _backup(conn, stamp: str) -> list[str]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    raw = conn.connection.driver_connection
    for table in ("universe", "instruments", "sim_position", "sim_account", "sim_trade", "fund_nav"):
        target = BACKUP_DIR / f"etf_only_p4_{stamp}_{table}.csv"
        with target.open("w", encoding="utf-8", newline="") as fh, raw.cursor() as cur:
            with cur.copy(f"COPY (SELECT * FROM {table}) TO STDOUT WITH CSV HEADER") as copy:
                for chunk in copy:
                    # psycopg3 的 COPY OUT 可能给 memoryview；两种都按字节解码。
                    if isinstance(chunk, memoryview):
                        chunk = chunk.tobytes()
                    fh.write(chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk)
        written.append(str(target))
        print(f"  备份 {table} -> {target.name}")
    return written


def _apply(conn, plan: dict, settings) -> dict:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backups = _backup(conn, stamp)
    retag = conn.exec_driver_sql(
        "update universe u set asset_type = 'etf' "
        "where u.asset_type = 'fund' "
        "and exists (select 1 from daily_bars d where d.code = u.code and d.asset_type = 'etf') "
        "and not exists (select 1 from universe v where v.code = u.code and v.asset_type = 'etf')"
    )
    dropped_universe = conn.exec_driver_sql("delete from universe where asset_type = 'fund'")
    retag_inst = conn.exec_driver_sql(
        "update instruments i set asset_type = 'etf' "
        "where i.asset_type = 'fund' "
        "and exists (select 1 from daily_bars d where d.code = i.code and d.asset_type = 'etf') "
        "and not exists (select 1 from instruments v where v.code = i.code and v.asset_type = 'etf')"
    )
    dropped_inst = conn.exec_driver_sql("delete from instruments where asset_type = 'fund'")
    trades = 0
    for item in plan["liquidations"]:
        conn.exec_driver_sql(
            "insert into sim_trade (account_id, trade_date, code, name, side, price, shares, amount, "
            "commission, stamp_tax, transfer_fee, total_fee, pnl, reason, regime) "
            "values (%s, %s, %s, %s, 'sell', %s, %s, %s, 0, 0, 0, %s, %s, "
            "'ETF-only P4 折现金（最后净值）', null)",
            (
                item["account_id"],
                item["nav_date"],
                item["code"],
                item["name"],
                Decimal(item["unit_nav"]),
                Decimal(item["shares"]),
                Decimal(item["amount"]),
                Decimal(item["fee"]),
                Decimal(item["pnl"]),
            ),
        )
        trades += 1
    removed_positions = conn.exec_driver_sql("delete from sim_position where asset_type = 'fund'")
    updates = []
    if plan["liquidations"]:
        account_id = plan["liquidations"][0]["account_id"]
        total_net = Decimal(plan["total_net"])
        # 两条 UPDATE，不能合成一条：同一条 UPDATE 里所有右值都读旧行，
        # 把 equity = cash + 市值 写在 cash = cash + net 旁边，算出来的是
        # 「旧现金 + 新持仓市值」，会把折现进来的钱悄悄从权益里丢掉。
        conn.exec_driver_sql(
            "update sim_account set cash = cash + %s, last_settle_date = %s, "
            "notes = coalesce(notes, '') || ' | 2026-11-23 ETF-only P4：3 只场外按最后净值折现金' "
            "where id = %s",
            (total_net, plan["asof"], account_id),
        )
        row = conn.exec_driver_sql(
            "update sim_account set equity = cash + coalesce((select sum(p.shares * coalesce("
            "    (select d.close from daily_bars d where d.code = p.code and d.asset_type = p.asset_type "
            "     order by d.trade_date desc limit 1), p.cost_price)) "
            "  from sim_position p where p.account_id = sim_account.id), 0) "
            "where id = %s returning cash, equity",
            (account_id,),
        ).fetchone()
        updates.append({"account_id": account_id, "cash": str(row[0]), "equity": str(row[1])})
    return {
        "stamp": stamp,
        "backups": backups,
        "universe_retagged": retag.rowcount,
        "universe_deleted": dropped_universe.rowcount,
        "instruments_retagged": retag_inst.rowcount,
        "instruments_deleted": dropped_inst.rowcount,
        "trades": trades,
        "positions_deleted": removed_positions.rowcount,
        "accounts": updates,
    }


def _verify(conn) -> dict:
    return {
        "universe_fund": _scalar(conn, "select count(*) from universe where asset_type = 'fund'"),
        "instruments_fund": _scalar(conn, "select count(*) from instruments where asset_type = 'fund'"),
        "sim_position_fund": _scalar(conn, "select count(*) from sim_position where asset_type = 'fund'"),
        "fund_universe_with_bars": _scalar(
            conn,
            "select count(*) from universe u where u.asset_type = 'fund' "
            "and exists (select 1 from daily_bars d where d.code = u.code)",
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="ETF-only P4：重标 + F 账户折现金")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只打印计划）")
    parser.add_argument("--config", "-c", type=Path, default=None)
    args = parser.parse_args()

    settings = load_settings(args.config)
    engine = get_engine(settings)
    with engine.begin() as conn:
        plan = _plan(conn, settings)
        print(json.dumps(plan, ensure_ascii=False, indent=2, default=str))
        if not args.apply:
            print("\n[dry-run] 加 --apply 才写库。")
            return 0
        result = _apply(conn, plan, settings)
        report = {"plan": plan, "result": result, "verify": _verify(conn)}
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        out = ROOT / "data" / "audit" / f"etf_only_p4_{result['stamp']}.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"\n报告已写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
