"""备份模拟仓台账（重跑前必做）。

为什么需要
----------
`sim run --backtest --reset` 会**清空** sim_account / sim_position /
sim_trade / sim_decision / sim_equity 五张表再重放。
改动了撮合或费用模型之后重跑是对的，但重跑前得留一份可回滚的快照——
否则一旦新结果有问题，旧台账就没了。

用法：
    python scripts/backup_sim.py              # 备份到 data/sim_backup_<时间戳>.json
    python scripts/backup_sim.py --list       # 列出已有备份
    python scripts/backup_sim.py --restore data/sim_backup_xxx.json

注意：
    * `data/` 已写进 .gitignore——备份体积可达数 MB，不该进版本库。
    * 恢复是**覆盖式**的：先清空五张表再写入，不做合并。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402
from app.models import (  # noqa: E402
    sim_account,
    sim_decision,
    sim_equity,
    sim_position,
    sim_trade,
)

#: 备份哪些表（顺序即删除顺序：先删子表再删主表，避免外键报错）
TABLES = ("sim_trade", "sim_decision", "sim_equity", "sim_position", "sim_account")

MODELS = {
    "sim_trade": sim_trade,
    "sim_decision": sim_decision,
    "sim_equity": sim_equity,
    "sim_position": sim_position,
    "sim_account": sim_account,
}


def backup() -> Path:
    settings = load_settings()
    engine = get_engine(settings)
    payload: dict[str, list[dict]] = {}
    for table in TABLES:
        frame = read_df(text(f"SELECT * FROM {table}"), engine=engine)  # noqa: S608 - 表名是固定白名单
        payload[table] = json.loads(frame.to_json(orient="records", date_format="iso"))
        print(f"  {table:16s} {len(frame):6d} 行")

    out_dir = ROOT / "data"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"sim_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n已备份到 {path}（{path.stat().st_size / 1024:.0f} KB）")
    return path


def list_backups() -> int:
    files = sorted((ROOT / "data").glob("sim_backup_*.json"))
    if not files:
        print("没有备份。先运行 python scripts/backup_sim.py")
        return 1
    print(f"共 {len(files)} 份备份：")
    for f in files:
        print(f"  {f.name}  {f.stat().st_size / 1024:.0f} KB")
    return 0


def _coerce(row: dict, columns: dict) -> dict:
    """把 JSON 里的字符串还原成数据库期望的类型（日期/时间/数值）。"""
    import datetime as _dt

    out: dict = {}
    for key, value in row.items():
        column = columns.get(key)
        if value is None or column is None:
            out[key] = value
            continue
        python_type = getattr(column.type, "python_type", None)
        if python_type is _dt.date and isinstance(value, str):
            out[key] = _dt.date.fromisoformat(value)
        elif python_type is _dt.datetime and isinstance(value, str):
            out[key] = _dt.datetime.fromisoformat(value)
        else:
            out[key] = value
    return out


def restore(path: Path) -> int:
    settings = load_settings()
    engine = get_engine(settings)
    payload = json.loads(path.read_text(encoding="utf-8"))

    with engine.begin() as conn:
        for table in TABLES:
            conn.execute(text(f"DELETE FROM {table}"))  # noqa: S608 - 固定白名单
        # 反向插入：先主表后子表
        for table in reversed(TABLES):
            rows = payload.get(table) or []
            if not rows:
                continue
            model = MODELS[table]
            columns = {c.name: c for c in model.columns}
            conn.execute(
                model.insert(),
                [_coerce({k: v for k, v in row.items() if k in columns}, columns) for row in rows],
            )
            print(f"  恢复 {table:16s} {len(rows):6d} 行")
    print(f"\n已从 {path.name} 恢复。注意：这是**覆盖式**恢复，原有数据已被清空。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="模拟仓台账备份/恢复")
    parser.add_argument("--list", action="store_true", help="列出已有备份")
    parser.add_argument("--restore", metavar="FILE", help="从指定备份文件恢复")
    args = parser.parse_args()

    if args.list:
        return list_backups()
    if args.restore:
        return restore(Path(args.restore))
    print(f"=== 备份模拟仓台账（{date.today()}）===")
    backup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
