from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine

settings = load_settings()
engine = get_engine(settings)
with engine.connect() as conn:
    def q(sql):
        return conn.execute(text(sql)).fetchall()

    print("instruments cols:", [r[0] for r in q("SELECT column_name FROM information_schema.columns WHERE table_name='instruments' ORDER BY ordinal_position")])
    print("universe cols:", [r[0] for r in q("SELECT column_name FROM information_schema.columns WHERE table_name='universe' ORDER BY ordinal_position")])
    print("bars by type:", q("SELECT asset_type, count(*), count(DISTINCT code) FROM daily_bars GROUP BY 1 ORDER BY 1"))
    print("multi-type codes:", q("SELECT code, array_agg(DISTINCT asset_type) FROM daily_bars GROUP BY code HAVING count(DISTINCT asset_type) > 1 LIMIT 20"))
    print("instr dup codes:", q("SELECT code, array_agg(asset_type) FROM instruments GROUP BY code HAVING count(DISTINCT asset_type) > 1 LIMIT 20"))
    print("uni dup codes:", q("SELECT code, array_agg(asset_type) FROM universe GROUP BY code HAVING count(DISTINCT asset_type) > 1 LIMIT 20"))
    print("instr types:", q("SELECT asset_type, count(*) FROM instruments GROUP BY 1 ORDER BY 1"))
    print("uni types:", q("SELECT asset_type, count(*) FROM universe GROUP BY 1 ORDER BY 1"))
    print("idx:", q("SELECT indexname FROM pg_indexes WHERE tablename='daily_bars'"))
    print("bars rows:", q("SELECT count(*) FROM daily_bars"))
