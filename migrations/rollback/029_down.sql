-- 回滚 029：删除冷却相关列。执行前请先导出 sync_state 相关行。
ALTER TABLE sync_state
    DROP COLUMN IF EXISTS observed_status,
    DROP COLUMN IF EXISTS observed_list_date,
    DROP COLUMN IF EXISTS unavailable_reason,
    DROP COLUMN IF EXISTS unavailable_until,
    DROP COLUMN IF EXISTS no_data_streak;
