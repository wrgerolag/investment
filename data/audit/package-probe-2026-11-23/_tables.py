from app.db import get_engine

e = get_engine()
with e.connect() as conn:
    print("tables", conn.exec_driver_sql(
        "select count(*) from information_schema.tables where table_schema='public' and table_type='BASE TABLE'"
    ).scalar())
    print("migrations", conn.exec_driver_sql("select count(*) from schema_version").scalar())
    print("latest", conn.exec_driver_sql("select version from schema_version order by version desc limit 3").fetchall())
