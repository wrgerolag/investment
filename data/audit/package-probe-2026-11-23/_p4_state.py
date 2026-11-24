from app.db import get_engine

e = get_engine()
with e.connect() as c:
    for label, sql in [
        ("universe_fund", "select count(*) from universe where asset_type='fund'"),
        ("universe_total", "select count(*) from universe"),
        ("instruments_fund", "select count(*) from instruments where asset_type='fund'"),
        ("instruments_total", "select count(*) from instruments"),
        ("sim_position_fund", "select count(*) from sim_position where asset_type='fund'"),
        ("daily_bars_fund", "select count(*) from daily_bars where asset_type='fund'"),
        ("fund_nav", "select count(*) from fund_nav"),
        ("sim_trade_f", "select count(*) from sim_trade where account_id='F-pool-fund'"),
    ]:
        print(label, c.exec_driver_sql(sql).scalar())
