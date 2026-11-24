from app.db import get_engine

e = get_engine()
Q = lambda s: e.connect().exec_driver_sql(s).fetchall()


def q(label, sql):
    print(f"--- {label}")
    for row in Q(sql)[:15]:
        print("   ", row)

q("600000 后复权价最后 6 天 (close*hfq)", """
select b.trade_date, b.close::numeric * a.hfq_factor as hfq_close, a.hfq_factor
from daily_bars b join adj_factor a on a.code=b.code and a.trade_date=b.trade_date and a.asset_type='stock'
where b.code='600000' and b.asset_type='stock' and b.adjust='none'
order by b.trade_date desc limit 6""" )

q("600000 因子相邻变化分布", """
with t as (
  select trade_date, hfq_factor, lag(hfq_factor) over (order by trade_date) prev
  from adj_factor where asset_type='stock' and code='600000')
select count(*) filter (where hfq_factor<>prev) changed,
       count(*) filter (where hfq_factor<prev) down,
       count(*) total,
       min(hfq_factor/prev) min_ratio
from t where prev is not null""" )

q("全库因子下降幅度分档", """
with t as (
  select hfq_factor, lag(hfq_factor) over (partition by code order by trade_date) prev
  from adj_factor where asset_type='stock')
select
  count(*) filter (where hfq_factor < prev) down,
  count(*) filter (where hfq_factor < prev * 0.999) down_gt_01pct,
  count(*) filter (where hfq_factor < prev * 0.99) down_gt_1pct,
  count(*) total
from t where prev is not null""" )

q("ETF 缺涨跌停的代码前 10", """
select code, count(*) n from etf_daily_ext where limit_up is null
group by 1 order by 2 desc limit 10""" )

q("ETF 缺涨跌停行的 pre_close 情况", """
select count(*) total,
       count(*) filter (where pre_close is null) pre_close_null,
       count(*) filter (where nav is null) nav_null
from etf_daily_ext where limit_up is null""" )

q("ETF 有涨跌停行的样例", "select code, trade_date, limit_up, limit_down, pre_close from etf_daily_ext where limit_up is not null limit 3" )
q("ETF ext 年份+是否缺 limit", """
select extract(year from trade_date) y, count(*) filter (where limit_up is null) miss, count(*) n
from etf_daily_ext group by 1 order by 1 limit 8""" )
q("trade_calendar 列", "select column_name from information_schema.columns where table_name='trade_calendar'" )
