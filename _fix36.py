from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine

settings = load_settings()
engine = get_engine(settings)
with engine.begin() as conn:
    before = conn.execute(text("SELECT version FROM schema_version WHERE version LIKE '036%' ORDER BY 1")).fetchall()
    conn.execute(text("DELETE FROM schema_version WHERE version LIKE '036_down%'"))
    after = conn.execute(text("SELECT version FROM schema_version WHERE version LIKE '036%' ORDER BY 1")).fetchall()
    print("before:", before, "after:", after)
