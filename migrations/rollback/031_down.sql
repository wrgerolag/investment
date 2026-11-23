-- ===========================================================================
-- 回滚 031-034：移除 daily_bars.asset_type
--
-- 前提：仅在 031 已成功执行（列存在）后使用。
-- 迁移只新增列、只改 asset_type 自身，不触碰 updated_at 与其他行情列，
-- 因此删列后表内容回到迁移前状态。脚本先把映射归档，便于复盘/重新应用。
--
-- 执行顺序（必须配合代码回滚）：
--   1) 停止调度器与所有同步进程；
--   2) 执行本脚本（先删约束，再删列；DROP COLUMN 只改元数据，不重写表）；
--   3) 部署不引用 asset_type 的旧代码，再恢复调度。
--   若先回代码、后回 SQL：旧代码 INSERT 不带 asset_type，会撞 NOT NULL。
--
-- 回滚后校验（必须全部满足）：
--   SELECT count(*), count(DISTINCT code), min(trade_date), max(trade_date),
--          sum(volume), sum(amount) FROM daily_bars;
--   与 data/audit/daily_bars_asset_type_baseline_20261120.json 的 baseline 一致。
--   SELECT count(*) FROM information_schema.columns
--    WHERE table_name='daily_bars' AND column_name='asset_type';  -- 0
-- ===========================================================================

CREATE TABLE IF NOT EXISTS daily_bars_asset_type_archive AS
SELECT code, adjust, asset_type, count(*) AS rows
FROM daily_bars
GROUP BY code, adjust, asset_type;

ALTER TABLE daily_bars
    DROP CONSTRAINT IF EXISTS ck_daily_bars_asset_type;

ALTER TABLE daily_bars
    DROP CONSTRAINT IF EXISTS ck_daily_bars_asset_type_not_null;

ALTER TABLE daily_bars
    ALTER COLUMN asset_type DROP DEFAULT;

ALTER TABLE daily_bars
    DROP COLUMN IF EXISTS asset_type;
