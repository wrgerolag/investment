-- ===========================================================================
-- 018_down.sql  回滚迁移 018（只删新增列与新增表，不动既有数据）
--
-- 注意：DROP COLUMN 会连带删除该列上由本迁移创建的索引，
--       因此先显式 DROP INDEX 再 DROP COLUMN，保证脚本可重复执行。
--       既有业务数据（trades / trade_plan / instruments 的原有列）完全不受影响。
-- ===========================================================================

DROP INDEX IF EXISTS idx_trades_plan;
DROP INDEX IF EXISTS idx_trade_plan_pending;
DROP INDEX IF EXISTS idx_position_adjustment_code;

ALTER TABLE trades DROP COLUMN IF EXISTS plan_id;
ALTER TABLE trades DROP COLUMN IF EXISTS suggested_price;
ALTER TABLE trades DROP COLUMN IF EXISTS slippage_pct;
ALTER TABLE trades DROP COLUMN IF EXISTS exec_source;

ALTER TABLE trade_plan DROP COLUMN IF EXISTS exit_rules_json;
ALTER TABLE trade_plan DROP COLUMN IF EXISTS trailing_json;
ALTER TABLE trade_plan DROP COLUMN IF EXISTS outcome_source;
ALTER TABLE trade_plan DROP COLUMN IF EXISTS actual_fill_price;
ALTER TABLE trade_plan DROP COLUMN IF EXISTS slippage_pct;

DROP TABLE IF EXISTS position_adjustment;

ALTER TABLE instruments DROP COLUMN IF EXISTS theme;
ALTER TABLE instruments DROP COLUMN IF EXISTS theme_source;
