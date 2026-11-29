-- 空别名沿用工作台原有计划。券商账户的计划与同日其他账户独立归档。
ALTER TABLE trade_plan ADD COLUMN ledger_alias varchar(32) NOT NULL DEFAULT '';
ALTER TABLE trade_plan DROP CONSTRAINT uq_trade_plan_key;
ALTER TABLE trade_plan ADD CONSTRAINT uq_trade_plan_key UNIQUE (plan_date, kind, code, ledger_alias);
CREATE INDEX idx_real_event_plan ON real_event (account_alias, plan_id) WHERE plan_id IS NOT NULL;
