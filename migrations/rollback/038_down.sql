-- 038_down.sql
-- 回滚 038：只删实验三表与 sim_account.kind，不动任何行情/流水/净值数据。

DROP INDEX IF EXISTS idx_sim_arm_metrics_experiment;
DROP TABLE IF EXISTS sim_arm_metrics;

DROP INDEX IF EXISTS idx_sim_experiment_arm_account;
DROP TABLE IF EXISTS sim_experiment_arm;

DROP INDEX IF EXISTS idx_sim_experiment_status;
DROP TABLE IF EXISTS sim_experiment;

ALTER TABLE sim_account DROP CONSTRAINT IF EXISTS ck_sim_account_kind;
ALTER TABLE sim_account DROP COLUMN IF EXISTS kind;
