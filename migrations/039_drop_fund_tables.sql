-- 039_drop_fund_tables.sql
-- ETF-only P5：场外基金三张表彻底下线（fund_nav / fund_profile / fund_peer_rank）。
-- 前置条件（缺一不可，见 docs/design/etf-only-migration.md §15）：
--   1. P3 代码清理已合并：app/ 下不再有对这三张表的读写（models.py 里的表定义同步删除）。
--   2. 已备份：data/backups/etf_only_p5_<stamp>_fund_*.csv（pg_dump/COPY 由 scripts/etf_only_p4.py 扩展或手工执行）。
--   3. universe / instruments / sim_position / daily_bars 的 fund 行已清零（P4 已完成）。
-- 不可逆：本迁移只删数据，不回填。回滚脚本 migrations/rollback/039_down.sql 仅能重建空表结构。

BEGIN;

DROP TABLE IF EXISTS fund_peer_rank;
DROP TABLE IF EXISTS fund_profile;
DROP TABLE IF EXISTS fund_nav;

-- 同步清掉 sync_state 里残留的场外净值水位（表存在但已无生产者）
DELETE FROM sync_state WHERE data_type IN ('fund_nav', 'fund_profile', 'fund_peer_rank');

COMMIT;
