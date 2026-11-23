-- 回滚 030：删除可交易标记列。执行前请先导出 instruments/universe 相关行。
DROP INDEX IF EXISTS idx_universe_tradable;
DROP INDEX IF EXISTS idx_instruments_tradable;
ALTER TABLE universe
    DROP COLUMN IF EXISTS exclude_reason,
    DROP COLUMN IF EXISTS tradable;
ALTER TABLE instruments
    DROP COLUMN IF EXISTS excluded_at,
    DROP COLUMN IF EXISTS exclude_source,
    DROP COLUMN IF EXISTS exclude_reason,
    DROP COLUMN IF EXISTS tradable;
