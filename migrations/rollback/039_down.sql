-- 039_down.sql
-- 039 删除了 fund_nav / fund_profile / fund_peer_rank 三张表及其全部数据。
-- 数据不可由本脚本恢复：需要历史净值/档案/排名时，从 data/backups/etf_only_p5_* 或厂商数据包重新导入。
--
-- 之所以保留一个"重建空表"的回滚：让回退后的旧版本代码至少能启动而不因缺表直接 500，
-- 但所有查询都会得到空集——这在业务上等价于"没有场外基金数据"，而不是恢复功能。

CREATE TABLE IF NOT EXISTS fund_nav (
    code        VARCHAR(16) NOT NULL,
    nav_date    DATE NOT NULL,
    unit_nav    NUMERIC(12,6),
    acc_nav     NUMERIC(12,6),
    daily_pct   NUMERIC(10,6),
    source      VARCHAR(32),
    PRIMARY KEY (code, nav_date)
);
