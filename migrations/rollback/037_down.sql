-- ===========================================================================
-- 037_down.sql  回滚 037_package_import
--
-- 只回滚本迁移新增的列与表；不碰既有 daily_bars 行（pre_close / src 里已导入的
-- 数值会随列一起消失，需要保留就把表导出成 csv 再回滚）。
-- ===========================================================================

DROP TABLE IF EXISTS import_run;
DROP TABLE IF EXISTS etf_daily_ext;
DROP TABLE IF EXISTS daily_valuation;
DROP TABLE IF EXISTS adj_factor;

ALTER TABLE daily_bars DROP COLUMN IF EXISTS src;
ALTER TABLE daily_bars DROP COLUMN IF EXISTS pre_close;
