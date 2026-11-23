-- ===========================================================================
-- 026_down.sql  回滚迁移 026
--
-- 删除 `sync_state.last_attempt_at`。该列只用于披露延迟节流，删掉后同步逻辑
-- 会退回到「每次运行都重试未确认日」，不会丢数据。
-- 注意：本脚本不动 schema_version；若要让 `afc migrate` 重新应用 026，
--       需另行 DELETE FROM schema_version WHERE version = '026'。
-- ===========================================================================

ALTER TABLE sync_state
    DROP COLUMN IF EXISTS last_attempt_at;
