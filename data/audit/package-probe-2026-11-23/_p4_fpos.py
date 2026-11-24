from app.db import get_engine

e = get_engine()
with e.connect() as conn:
    rows = conn.exec_driver_sql(
        "select code, name, asset_type, shares, cost_price, open_date from sim_position where account_id='F-pool-fund'"
    ).fetchall()
    for r in rows:
        print(r)
    print("count", len(rows))
    print("recent trades", conn.exec_driver_sql(
        "select trade_date, code, side, price, shares from sim_trade where account_id='F-pool-fund' order by trade_date desc limit 8"
    ).fetchall())
