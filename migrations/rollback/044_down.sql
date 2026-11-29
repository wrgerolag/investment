-- 同日同代码已有多个账户计划时，恢复三列唯一键会失败，需先保留归档。
ALTER TABLE trade_plan DROP CONSTRAINT uq_trade_plan_key;
ALTER TABLE trade_plan ADD CONSTRAINT uq_trade_plan_key UNIQUE (plan_date, kind, code);
ALTER TABLE trade_plan DROP COLUMN ledger_alias;
DROP INDEX idx_real_event_plan;
