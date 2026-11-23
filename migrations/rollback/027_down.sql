-- 回滚 027：删除逐标的状态列（不影响其它表）
ALTER TABLE universe
    DROP COLUMN IF EXISTS data_status,
    DROP COLUMN IF EXISTS data_status_reason,
    DROP COLUMN IF EXISTS data_status_at;
