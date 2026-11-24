from app.db import get_engine

e = get_engine()
with e.begin() as conn:
    row = conn.exec_driver_sql(
        "update sim_account set equity = cash + coalesce((select sum(p.shares * coalesce("
        "    (select d.close from daily_bars d where d.code = p.code and d.asset_type = p.asset_type "
        "     order by d.trade_date desc limit 1), p.cost_price)) "
        "  from sim_position p where p.account_id = sim_account.id), 0) "
        "where id = 'F-pool-fund' returning cash, equity"
    ).fetchone()
    print("F cash/equity", row)
    print("positions", conn.exec_driver_sql(
        "select code, asset_type, shares, cost_price from sim_position where account_id='F-pool-fund'"
    ).fetchall())
