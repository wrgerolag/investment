-- ===========================================================================
-- 034_daily_bars_asset_type_drop_default.sql
--
-- 删掉 031 的临时默认值。必须在写入路径（sync / 补退市 / 其他 INSERT）
-- 已经显式提供 asset_type 之后执行，否则新写入会因 NOT NULL 直接失败——
-- 这是刻意的 fail-closed：宁可同步报错，也不允许新行静默落成 stock。
-- ===========================================================================

ALTER TABLE daily_bars
    ALTER COLUMN asset_type DROP DEFAULT;
