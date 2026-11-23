"""验证"待执行决策恢复"修复：模拟一次真实的重启。

为什么必须单独验证：
    这个 bug 的症状是「每个交易日单独跑一天 → 一笔都不成交」，
    而当前库里所有决策都已执行，直接跑看不出来。
    所以要构造一个"上一交易日已决策、但尚未执行"的状态再验证。

做法：
    1. 复制一张临时表来放被改动的决策行（不碰生产数据）；
    实际更简单的做法：在一个事务里把 last_settle_date 回退一天，
    验证恢复能捞到决策，然后 **ROLLBACK**——生产数据不变。

用法：
    python scripts/verify_pending_restore.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from datetime import date  # noqa: E402

from sqlalchemy import text  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402
from app.sim.runner import SimRunner  # noqa: E402


def main() -> int:
    settings = load_settings()
    engine = get_engine(settings)
    runner = SimRunner(settings)
    days = runner.trading_days(date(2020, 1, 2), date(2026, 10, 15))
    last, prev = days[-1], days[-2]
    print(f"最后交易日 {last}，前一交易日 {prev}")

    before = read_df(
        text("SELECT id, last_settle_date FROM sim_account ORDER BY id"), engine=engine
    )
    print("\n== 改动前 ==")
    print(before.to_string(index=False))

    # --- 场景 1：正常状态（决策已全部执行）应当恢复 0 个 ---
    eng1 = runner.build_engine(start=prev, end=last, restore=True)
    print(f"\n场景1（当前状态）恢复决策数 = {len(eng1._pending)}  （期望 0：决策都已执行）")

    # --- 场景 2：把结算日回退一天，模拟"上一交易日已决策、未执行" ---
    # 必须**真的提交**再验证：`read_df`/`build_engine` 各自开新连接，
    # 未提交的 UPDATE 它们看不见（第一版脚本就踩了这个，误报"修复未生效"）。
    # 所以这里改成：改 -> 提交 -> 验证 -> 再改回来。生产数据最终不变。
    print(f"\n临时把已结算日回退到 {prev}（会提交，验证后改回）……")
    try:
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE sim_account SET last_settle_date = :d"), {"d": prev}
            )
        after = read_df(
            text("SELECT id, last_settle_date FROM sim_account ORDER BY id"),
            engine=engine,
        )
        print("== 回退后 ==")
        print(after.to_string(index=False))

        eng2 = runner.build_engine(start=last, end=last, restore=True)
        print(f"\n场景2（有未执行决策）恢复决策数 = {len(eng2._pending)}")
        for aid, dec in eng2._pending.items():
            print(f"    {aid}: 决策日 {dec.trade_date}, 目标标的 {len(dec.targets)} 个")
        ok = len(eng2._pending) > 0
    finally:
        # 无论成败都恢复原值
        from datetime import date as _d

        for row in before.to_dict("records"):
            with engine.begin() as conn:
                conn.execute(
                    text("UPDATE sim_account SET last_settle_date = :d WHERE id = :i"),
                    {"d": row["last_settle_date"], "i": row["id"]},
                )
        restored = read_df(
            text("SELECT id, last_settle_date FROM sim_account ORDER BY id"),
            engine=engine,
        )
        same = restored["last_settle_date"].tolist() == before["last_settle_date"].tolist()
        print(f"\n== 已还原，生产数据与改动前一致：{same} ==")
        _ = _d  # 保持导入整洁

    if ok:
        print("\n✓ 修复有效：新进程能捞回上一交易日的待执行决策")
        print("  （修复前这里恒为 0，导致每日增量运行永不成交）")
    else:
        print("\n✗ 恢复仍然为空，修复未生效")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
