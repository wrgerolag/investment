
from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
s = load_settings(); eng = get_engine(s)
with eng.connect() as c:
    print("adjust none:", c.execute(text("select count(*) from daily_bars where adjust='none'")).scalar())
    print("source like pkg:", c.execute(text("select count(*) from daily_bars where source like 'pkg%'")).scalar())
    print("valuation rows:", c.execute(text("select count(*) from daily_valuation")).scalar())
    print("sources recent:", c.execute(text("select source, count(*), max(trade_date) from daily_bars group by 1 order by 2 desc limit 8")).fetchall())
    print("valuation max date:", c.execute(text("select max(trade_date) from daily_valuation")).scalar())
