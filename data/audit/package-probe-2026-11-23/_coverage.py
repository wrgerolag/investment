from app.db import get_engine

e = get_engine()
with e.connect() as conn:
    print("total", conn.exec_driver_sql("select count(*) from daily_bars where src like 'pkg:' || chr(37)").scalar())
    print("codes", conn.exec_driver_sql("select count(distinct code) from daily_bars where src like 'pkg:' || chr(37)").scalar())
    rows = conn.exec_driver_sql(
        "select extract(year from trade_date) y, count(*) from daily_bars group by 1 order by 1"
    ).fetchall()
    print("years", [(int(y), n) for y, n in rows])
