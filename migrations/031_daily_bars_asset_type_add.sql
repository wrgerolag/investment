-- ===========================================================================
-- 031_daily_bars_asset_type_add.sql
--
-- 给核心行情表加“行情归属”列。只做加列，不回填、不加约束。
--
-- 为什么带 DEFAULT 'stock'
--   PostgreSQL 11+ 的 ADD COLUMN ... DEFAULT 只写元数据，不重写 1,900 万行；
--   不加默认值则要为每一行写 NULL，等价于全表重写。这个默认值**只服务于
--   加列动作**，回填规则仍然由 032 的逐行映射断言决定，034 会删掉默认值。
--
-- 为什么必须单独一个迁移文件
--   run_migrations 是“一个文件一个事务”。若把加列和回填放在同一事务，
--   ADD COLUMN 拿到的 ACCESS EXCLUSIVE 会一直持有到回填结束，整表不可读写。
-- ===========================================================================

ALTER TABLE daily_bars
    ADD COLUMN IF NOT EXISTS asset_type VARCHAR(16) DEFAULT 'stock';

COMMENT ON COLUMN daily_bars.asset_type IS
    '行情归属：stock/etf/index。场外基金净值在 fund_nav，不落此表。';
