-- ===========================================================================
-- 023_down.sql  回滚迁移 023（把被删的 ETF none 行与同步水位键整行插回）
--
-- 原则：
--   * 从归档表还原，**不重新抓数**（抓回来的值可能已变，不是原值）；
--   * ON CONFLICT DO NOTHING：不覆盖回补后的 qfq 行，也不覆盖用户后来
--     自己写入的同键行；
--   * 不删除回补进来的 qfq 行——那是 023 之前的独立动作（ETF 补数），
--     回滚 023 只撤销「删 none」这一步；
--   * 不动 schema_version（与 022_down / 025_down 一致，由调用方决定）。
-- ===========================================================================

INSERT INTO daily_bars
    (code, trade_date, open, high, low, close, volume, amount, pct_chg, adjust, source, updated_at)
SELECT code, trade_date, open, high, low, close, volume, amount, pct_chg, adjust, source, updated_at
FROM daily_bars_none_archive
ON CONFLICT (code, trade_date, adjust) DO NOTHING;

INSERT INTO sync_state
    (code, data_type, adjust, last_date, last_success_at, last_error, retry_count, updated_at)
SELECT code, data_type, adjust, last_date, last_success_at, last_error, retry_count, updated_at
FROM sync_state_none_archive
ON CONFLICT (code, data_type, adjust) DO NOTHING;

DROP TABLE IF EXISTS daily_bars_none_archive;
DROP TABLE IF EXISTS sync_state_none_archive;