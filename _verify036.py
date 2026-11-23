from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine

engine = get_engine(load_settings())
with engine.connect() as conn:
    q = lambda s: conn.execute(text(s)).fetchall()
    print("asset rows:", q("SELECT count(*) FROM asset")[0][0])
    print("by type:", q("SELECT asset_type, count(*) FROM asset GROUP BY 1 ORDER BY 1"))
    print("by source:", q("SELECT source, count(*) FROM asset GROUP BY 1 ORDER BY 2 DESC"))
    print("dup codes:", q("SELECT code, array_agg(asset_type ORDER BY asset_type) t FROM asset GROUP BY code HAVING count(*)>1 ORDER BY code LIMIT 20"))
    print("dup codes count:", q("SELECT count(*) FROM (SELECT code FROM asset GROUP BY code HAVING count(*)>1) s")[0][0])
    print("000905:", q("SELECT asset_type,name,listing_status,tradable,source FROM asset WHERE code='000905'"))
    print("000016:", q("SELECT asset_type,name,listing_status,tradable,source FROM asset WHERE code='000016'"))
    print("000001:", q("SELECT asset_type,name,source FROM asset WHERE code='000001'"))
    print("constraints:", q("SELECT conname FROM pg_constraint WHERE conrelid='daily_bars'::regclass ORDER BY 1"))
    print("indexes:", q("SELECT indexname FROM pg_indexes WHERE tablename='daily_bars' ORDER BY 1"))
    print("status mix:", q("SELECT listing_status, count(*) FROM asset GROUP BY 1 ORDER BY 2 DESC"))
