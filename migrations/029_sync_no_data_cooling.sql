-- 连续无记录确认与冷却（2026-11-19）
-- 目的：连续 3 次由正常应答的源确认「查不到该标的」后，标记不可用并转月度重试；
--       上市日/标的状态变化时立即恢复抓取。
ALTER TABLE sync_state
    ADD COLUMN IF NOT EXISTS no_data_streak INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS unavailable_until DATE,
    ADD COLUMN IF NOT EXISTS unavailable_reason TEXT,
    ADD COLUMN IF NOT EXISTS observed_list_date DATE,
    ADD COLUMN IF NOT EXISTS observed_status VARCHAR(16);
