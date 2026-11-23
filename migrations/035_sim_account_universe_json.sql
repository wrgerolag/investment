-- ===========================================================================
-- 035_sim_account_universe_json.sql
--
-- 模拟仓从「配置里手写 2-3 只 ETF」升级为「从股票池/基金池按流动性冻结
-- 候选池」。池子必须落库，否则每次重启都会重新选一遍，同一账户的历史
-- 会在不知不觉中被改写成另一批标的，前向记录也就作废了。
--
-- 结构：{version, as_of, spec, codes, asset_types, members, stats}
-- 读取方：app/sim/pool.py:PoolResult.from_json；写入方：engine._persist_account。
-- ===========================================================================

ALTER TABLE sim_account
    ADD COLUMN IF NOT EXISTS universe_json TEXT;

COMMENT ON COLUMN sim_account.universe_json IS
    '冻结的候选池快照（pool.PoolResult；codes/asset_types/as_of/spec/stats）';
