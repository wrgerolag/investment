"""生成离线交易日历缓存文件 data/trade_calendar.txt。

用途：网络不可用（断网/数据源被封）时，仍能正确判断交易日，
避免把春节、国庆这类长假误当成交易日去拉数据。

联网时运行一次即可，之后无需再跑：
    python scripts/build_calendar_cache.py
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "data" / "trade_calendar.txt"


def fetch_from_akshare() -> list[date]:
    import akshare as ak

    frame = ak.tool_trade_date_hist_sina()
    column = "trade_date" if "trade_date" in frame.columns else frame.columns[0]
    days: list[date] = []
    for value in frame[column].tolist():
        text = str(value)[:10]
        try:
            days.append(date.fromisoformat(text))
        except ValueError:
            continue
    return sorted(set(days))


def fetch_from_database() -> list[date]:
    """从本地数据库读取已缓存的日历。"""
    sys.path.insert(0, str(ROOT))
    from sqlalchemy import select

    from app.db import get_engine
    from app.models import trade_calendar

    engine = get_engine()
    with engine.connect() as conn:
        rows = conn.execute(
            select(trade_calendar.c.trade_date).where(trade_calendar.c.is_open.is_(True))
        ).scalars().all()
    return sorted({d for d in rows if d})


def main() -> int:
    days: list[date] = []
    for label, loader in (("akshare", fetch_from_akshare), ("数据库", fetch_from_database)):
        try:
            days = loader()
            if days:
                print(f"已从{label}取得 {len(days)} 个交易日（{days[0]} ~ {days[-1]}）")
                break
        except Exception as exc:  # noqa: BLE001
            print(f"从{label}读取失败：{type(exc).__name__}: {exc}")

    if not days:
        print("两种方式都失败，未生成文件。请联网后重试，或先跑一次 sync。")
        return 1

    # 顺带补齐到「今天 + 一年」的工作日占位（真实节假日以数据源为准）
    last = days[-1]
    horizon = date.today() + timedelta(days=365)
    probe = last + timedelta(days=1)
    extra: list[date] = []
    while probe <= horizon:
        if probe.weekday() < 5:
            extra.append(probe)
        probe += timedelta(days=1)

    TARGET.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# 交易日历缓存（每行一个交易日，YYYY-MM-DD）",
             "# 由 scripts/build_calendar_cache.py 生成；联网后可重新生成以修正节假日",
             f"# 数据源日期范围：{days[0]} ~ {days[-1]}，共 {len(days)} 个交易日"]
    lines += [d.isoformat() for d in days]
    lines.append("# --- 以下为超出数据源范围的周一至周五占位（节假日可能不准，联网后会被覆盖）---")
    lines += [d.isoformat() for d in extra]
    TARGET.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"已写入 {TARGET}（{len(days)} 个交易日 + {len(extra)} 个占位工作日）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
