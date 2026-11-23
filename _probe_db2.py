from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
s = load_settings()
eng = get_engine(s)
with eng.connect() as c:
    names = [r[0] for r in c.execute(text("select tablename from pg_tables where schemaname='public' order by 1"))]
    print("tables:", ",".join(names))
    for t in ("daily_bars", "adj_factor", "daily_valuation", "etf_daily_ext", "import_run", "trade_calendar"):
        if t in names:
            n = c.execute(text(f"select count(*) from {t}")).scalar()
            print(t, "rows=", n)
        else:
            print(t, "MISSING")
    print("db cols:", [r[0] for r in c.execute(text("select column_name from information_schema.columns where table_name='daily_bars' order by ordinal_position"))])
    print("uq:", [ (r[0], r[1]) for r in c.execute(text("select indexname, indexdef from pg_indexes where tablename='daily_bars'"))])
    try:
        print("cal range:", c.execute(text("select min(trade_date), max(trade_date), count(*) from trade_calendar where is_open")).fetchone())
    except Exception as e:
        print("cal err", e)
