from app.db import get_engine

e = get_engine()
Q = lambda s: e.connect().exec_driver_sql(s).fetchall()


def q(label, sql):
    print(f"--- {label}")
    for row in Q(sql)[:12]:
        print("   ", row)

q("OHLC 非法前 5 行", """
select code, trade_date, open, high, low, close, src
from daily_bars where asset_type='stock' and adjust='none'
  and (high < greatest(open,close) or low > least(open,close) or open<=0 or high<=0 or low<=0 or close<=0)
order by trade_date """ )

q("不在日历的行按年", """
select extract(year from d.trade_date) y, count(*) n
from daily_bars d left join trade_calendar c on c.trade_date=d.trade_date
where d.asset_type='stock' and d.adjust='none' and (c.is_open is distinct from true)
group by 1 order by 1""" )

q("日历范围", "select min(trade_date), max(trade_date), count(*) from trade_calendar where is_open" )
q("日历 1990-2018 天数", "select extract(year from trade_date) y, count(*) from trade_calendar where is_open group by 1 order by 1" )
q("库内最早日期", "select min(trade_date), max(trade_date) from daily_bars where asset_type='stock' and adjust='none'" )
q("adj_factor 资产分布", "select asset_type, count(*), count(distinct code), min(trade_date), max(trade_date) from adj_factor group by 1" )
q("000004 因子最后 6 行", "select trade_date, hfq_factor from adj_factor where asset_type='stock' and code='000004' order by trade_date desc limit 6" )
q("600000 因子前后各 3", "select trade_date, hfq_factor from adj_factor where asset_type='stock' and code='600000' order by trade_date limit 3" )
q("600000 因子尾 3", "select trade_date, hfq_factor from adj_factor where asset_type='stock' and code='600000' order by trade_date desc limit 3" )
q("日线 600000 尾 3", "select trade_date, close, pre_close from daily_bars where code='600000' and asset_type='stock' and adjust='none' order by trade_date desc limit 3" )
q("ETF ext 缺 limit 的年份", """
select extract(year from e.trade_date) y, count(*) n, count(*) filter (where e.limit_up is null) miss
from etf_daily_ext e group by 1 order by 1 desc limit 8""" )
q("ETF ext 总行数", "select count(*), count(*) filter (where limit_up is null) from etf_daily_ext" )
