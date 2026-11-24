from app.db import get_engine

e = get_engine()
with e.connect() as conn:
    print("F account", conn.exec_driver_sql(
        "select id, cash, equity, status, last_settle_date from sim_account where id='F-pool-fund'"
    ).fetchall())
    print("fund positions", conn.exec_driver_sql(
        "select account_id, code, name, shares, cost_price, open_date, lots_json from sim_position where asset_type='fund'"
    ).fetchall())
    print("last nav", conn.exec_driver_sql(
        "select code, nav_date, unit_nav from fund_nav f where nav_date=(select max(nav_date) from fund_nav g where g.code=f.code) and code in (select code from sim_position where asset_type='fund')"
    ).fetchall())
    print("fund trades", conn.exec_driver_sql(
        "select trade_date, code, side, price, shares from sim_trade where account_id='F-pool-fund' and code in (select code from sim_position where asset_type='fund') order by trade_date desc limit 5"
    ).fetchall())
