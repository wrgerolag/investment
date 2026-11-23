from pathlib import Path
from app.data.import_pkg import reader, schema_stock, schema_etf, schema_factor

stock_root = Path("D:/BaiduNetdiskDownload/股票历史数据")
etf_root = Path("D:/BaiduNetdiskDownload/ETF历史数据")

# 1) 股票日K：year 2000 zip 的第一个成员
zips = reader.year_zip_paths(stock_root, [2000, 2026])
print("stock zips:", [(y, p.name) for y, p in zips])
for table in reader.iter_zip_tables(zips[0][1]):
    rows = []
    for row, line, cells in schema_stock.iter_rows(table):
        rows.append(row)
        if len(rows) >= 3:
            break
    print("stock header:", table.header[:6], "...")
    for r in rows:
        print("stock row:", r.code, r.trade_date, r.close, r.pre_close, r.volume, r.amount, "pct", r.pct_chg)
    break

# 2) ETF 日线目录
daily_dir = reader.find_subdir(etf_root, "ETF日线")
print("etf subdirs:", sorted(p.name for p in daily_dir.iterdir())[:5])
sub = reader.find_subdir(daily_dir, "ETF_Daily_2005_2025")
for table in reader.iter_dir_tables(sub):
    rows = []
    for row, line, cells in schema_etf.iter_rows(table):
        rows.append(row)
        if len(rows) >= 2:
            break
    print("etf file:", table.name, "cols:", len(table.header))
    for r in rows:
        print("etf row:", r.code, r.trade_date, r.close, r.pre_close, r.volume, r.amount, "nav", getattr(r, "nav", None))
    break

# 3) 因子
for name, root, fn in (
    ("stock-hfq", reader.find_subdir(stock_root, "复权因子"), schema_factor.iter_factor_rows),
    ("etf-hfq", reader.find_subdir(etf_root, "基金_复权因子"), schema_factor.iter_factor_rows),
):
    z = sorted(root.glob("*.zip"))
    print(name, "zips:", [p.name for p in z])
    target = [p for p in z if "后复权" in p.name]
    if not target:
        continue
    for table in reader.iter_zip_tables(target[0]):
        rows = []
        for item in fn(table):
            rows.append(item)
            if len(rows) >= 3:
                break
        print(name, "member:", table.name, "header:", table.header)
        for it in rows:
            row = it[0] if isinstance(it, tuple) else it
            print(name, "row:", row)
        break
