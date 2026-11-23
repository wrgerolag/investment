-- 028 回滚：移除生命周期字段与退市名录缓存。
DROP TABLE IF EXISTS instrument_delistings;
DROP INDEX IF EXISTS idx_instruments_lifecycle_status;
ALTER TABLE instruments
    DROP COLUMN IF EXISTS lifecycle_checked_at,
    DROP COLUMN IF EXISTS lifecycle_source,
    DROP COLUMN IF EXISTS delist_date,
    DROP COLUMN IF EXISTS list_date,
    DROP COLUMN IF EXISTS lifecycle_status;
