from app.db import get_engine

e = get_engine()
with e.connect() as conn:
    for t in ("sim_account", "sim_position", "sim_trade"):
        cols = conn.exec_driver_sql(
            "select column_name from information_schema.columns where table_name=%s order by ordinal_position",
            (t,),
        ).fetchall()
        print(t, [c[0] for c in cols])
