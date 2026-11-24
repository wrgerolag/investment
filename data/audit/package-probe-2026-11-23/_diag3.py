from app.db import get_engine

e = get_engine()
Q = lambda s: e.connect().exec_driver_sql(s).fetchall()


def q(label, sql):
    print(f"--- {label}")
    for row in Q(sql)[:12]:
        print("   ", row)

q("600000 hfq_close 最后 6 天", """
select b.trade_date, round(b.close::numeric * a.hfq_factor, 4) hfq, a.hfq_factor
from daily_bars b join adj_factor a on a.code=b.code and a.trade_date=b.trade_date and a.asset_type='stock'
where b.code='600000' and b.asset_type='stock' and b.adjust='none'
order by b.trade_date desc limit 6""" )

q("600000 因子变化次数", """
with t as (select hfq_factor, lag(hfq_factor) over (order by trade_date) prev
  from adj_factor where asset_type='stock' and code='600000')
select count(*) filter (where hfq_factor<>prev) changed, count(*) total from t where prev is not null""" )

q("ETF ext 列", "select column_name from information_schema.columns where table_name='etf_daily_ext' order by ordinal_position" )
q("ETF 缺涨跌停按 nav 是否为空", """
select count(*) total, count(*) filter (where nav is null) nav_null from etf_daily_ext where limit_up is null""" )
q("ETF 有涨跌停按年份", """
select extract(year from trade_date) y, count(*) filter (where limit_up is not null) has_limit, count(*) n
from etf_daily_ext group by 1 order by 1 limit 10""" )
q("ETF 缺涨跌停行样例", """
select code, trade_date, nav, acc_nav from etf_daily_ext where limit_up is null order by trade_date desc limit 5""" )
q("159917 区间", "select min(trade_date), max(trade_date), count(*), count(*) filter (where limit_up is not null) from etf_daily_ext where code='159917'" )
