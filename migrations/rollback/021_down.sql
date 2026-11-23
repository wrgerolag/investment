-- ===========================================================================
-- 021_down.sql  回滚迁移 021（只删本迁移新增的表与索引，不动任何既有数据）
--
-- sim_trade / sim_position / sim_account / sim_equity / sim_decision 里的
-- E 账户历史行不受本回滚影响；如需一并清除，用 `afc sim reset`。
-- ===========================================================================

DROP INDEX IF EXISTS idx_sim_advice_plan_date;
DROP INDEX IF EXISTS idx_sim_advice_account_code;
DROP INDEX IF EXISTS idx_sim_advice_account_status;

DROP TABLE IF EXISTS sim_advice_order;