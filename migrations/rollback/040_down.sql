-- ===========================================================================
-- 040_down.sql  回滚 040：删除阶梯因子表与重建台账
--
-- 数据可恢复：阶梯因子可由 scripts/rebuild_adjust_factors.py 重新抓取
-- （baostock query_adjust_factor），台账会随重建一起生成。
-- 注意：回滚后读取层若已切到 raw×factor 口径，需同时回退代码提交。
-- ===========================================================================

DROP TABLE IF EXISTS adj_factor_build;
DROP TABLE IF EXISTS adj_factor_step;
