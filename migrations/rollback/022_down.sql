-- ===========================================================================
-- 022_down.sql  回滚迁移 022（成交量股/份 → 还原成原来的手）
--
-- **按归档表逐行还原 old_volume**，不靠「除以 100」反推：
-- 反向判据会误伤本来就是股的行（同一代码可能混有东财手与新浪股），
-- 归档表才是「哪些行被改过、原值是多少」的唯一依据。
--
-- 只还原被 022 改过的行；其余 17,173,332 行不受影响。
-- 还原后删归档表，脚本可重复执行（第二次 UPDATE 命中 0 行）。
-- 注意：本脚本不动 schema_version；若要让 `afc migrate` 重新应用 022，
--       需另行 DELETE FROM schema_version WHERE version = '022'。
-- ===========================================================================

UPDATE daily_bars b
SET volume = a.old_volume,
    updated_at = now()
FROM daily_bars_volume_archive a
WHERE b.code = a.code AND b.trade_date = a.trade_date AND b.adjust = a.adjust;

DROP TABLE IF EXISTS daily_bars_volume_archive;