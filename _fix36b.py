from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine

with get_engine(load_settings()).begin() as conn:
    rows = conn.execute(text("SELECT version FROM schema_version WHERE version LIKE '036%'")).fetchall()
    conn.execute(text("DELETE FROM schema_version WHERE version = '036_asset_identity'"))
    print("cleared:", rows)
