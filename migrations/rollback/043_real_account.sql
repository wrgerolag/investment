ALTER TABLE trade_plan DROP COLUMN etf_batch_id;
DROP TABLE plan_execution_event, etf_plan_batch, account_day, account_ledger;
ALTER TABLE trades DROP COLUMN asset_type;
