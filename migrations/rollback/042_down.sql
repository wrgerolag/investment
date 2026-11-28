-- 042_real_ledger.sql 的回滚：按依赖倒序删表。
-- 只删本迁移建的对象，不碰 041 及更早的表。
DROP TABLE IF EXISTS real_day_lock;
DROP TABLE IF EXISTS real_position_snapshot;
DROP TABLE IF EXISTS real_snapshot;
DROP TABLE IF EXISTS real_event;
DROP TABLE IF EXISTS real_account;
