-- ===========================================================================
-- 033_daily_bars_asset_type_constraints.sql
--
-- 加约束。用 NOT VALID -> VALIDATE 而不是直接 ADD CONSTRAINT：
--   * ADD CONSTRAINT ... CHECK 不带 NOT VALID 会拿 ACCESS EXCLUSIVE 扫全表；
--   * VALIDATE CONSTRAINT 只拿 SHARE UPDATE EXCLUSIVE，不阻塞读写。
-- SET NOT NULL 前先 VALIDATE 一个 IS NOT NULL CHECK，PostgreSQL 会复用
-- 已验证的约束跳过第二次全表扫描，把 ACCESS EXCLUSIVE 压到毫秒级。
-- ===========================================================================

ALTER TABLE daily_bars
    ADD CONSTRAINT ck_daily_bars_asset_type
    CHECK (asset_type IN ('stock', 'etf', 'index')) NOT VALID;

ALTER TABLE daily_bars
    VALIDATE CONSTRAINT ck_daily_bars_asset_type;

ALTER TABLE daily_bars
    ADD CONSTRAINT ck_daily_bars_asset_type_not_null
    CHECK (asset_type IS NOT NULL) NOT VALID;

ALTER TABLE daily_bars
    VALIDATE CONSTRAINT ck_daily_bars_asset_type_not_null;

ALTER TABLE daily_bars
    ALTER COLUMN asset_type SET NOT NULL;
