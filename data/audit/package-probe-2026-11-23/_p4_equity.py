from app.db import get_engine

e = get_engine()
with e.connect() as conn:
    cols = [c[0] for c in conn.exec_driver_sql(
        "select column_name from information_schema.columns where table_name='sim_equity' order by ordinal_position"
    ).fetchall()]
    print("cols", cols)
    rows = conn.exec_driver_sql(
        "select * from sim_equity where account_id='F-pool-fund' order by trade_date desc limit 4"
    ).fetchall()
    for row in rows:
        print(dict(zip(cols, row)))
