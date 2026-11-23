-- ===========================================================================
-- 019_pick_review_fixes.sql  选股/选基审查修复（见 docs/pick-logic-review-2026-11-14.md）
--
-- 本次审查发现：读路径按 asset_type 拆分了，写路径（方案生成）没有。
-- 这条迁移是「把生成器拆成 stock / fund,etf 两线」的**硬前置**：
-- 旧唯一键 (plan_date, action, code) 不含 asset_type，而六位代码在基金与
-- 股票之间会重码（000411 既是景顺长城优质成长股票A，也是 A 股英特集团）。
-- 不先改约束就拆生成器，两条线会在同一天互相 upsert 覆盖，方案静默消失。
--
-- 同时修：
--   * ck_action_plan_status 少了 'skipped' —— 前端「跳过」按钮在 PG 上必然 500，
--     SQLite 内存镜像不建 CHECK，单测永远测不出来。
--   * universe 缺收益快照的数据日期 —— 新鲜度横幅只看 daily_bars，
--     于是「数据已是最新交易日」与「评分用的是一个月前的 ret_*」并存。
--   * fund_peer_rank.as_of 语义是「抓取日」，缺真正的「排名数据日」。
--   * action_plan 缺评分口径标记 —— 候选表与方案表分数不同源却无说明。
--
-- 幂等：全部用 IF [NOT] EXISTS，重复执行安全。
-- ===========================================================================

-- 1) action_plan 唯一键加入 asset_type ---------------------------------------
-- 先按新键清掉历史重复（保留 id 最大的那条），否则 ADD CONSTRAINT 会失败。
DELETE FROM action_plan a
USING action_plan b
WHERE a.id < b.id
  AND a.plan_date = b.plan_date
  AND a.action = b.action
  AND a.code = b.code
  AND COALESCE(a.asset_type, 'fund') = COALESCE(b.asset_type, 'fund');

ALTER TABLE action_plan DROP CONSTRAINT IF EXISTS uq_action_plan_key;
ALTER TABLE action_plan ADD CONSTRAINT uq_action_plan_key
    UNIQUE (plan_date, action, code, asset_type);

-- 2) 状态机补上 skipped ------------------------------------------------------
ALTER TABLE action_plan DROP CONSTRAINT IF EXISTS ck_action_plan_status;
ALTER TABLE action_plan ADD CONSTRAINT ck_action_plan_status CHECK (
    status IN ('pending', 'done', 'expired', 'cancelled', 'skipped')
);

-- 3) 方案评分口径留痕 --------------------------------------------------------
ALTER TABLE action_plan ADD COLUMN IF NOT EXISTS score_basis VARCHAR(32);
COMMENT ON COLUMN action_plan.score_basis IS
    '生成该方案所用筛选口径：screen_coarse（粗筛）/ screen_nav（含 NAV 精算加分）；候选表分数不同源时必须标注';

-- 4) universe：收益快照日期 + 标的状态 ---------------------------------------
ALTER TABLE universe ADD COLUMN IF NOT EXISTS returns_as_of DATE;
COMMENT ON COLUMN universe.returns_as_of IS
    'ret_*/pos_5y 这批快照对应的数据日期；与 daily_bars 最新交易日分开判定新鲜度。'
    '历史行用 updated_at::date 回填（是写入日下界，不是精确数据日，标注为保守估计）。';
UPDATE universe
   SET returns_as_of = updated_at::date
 WHERE returns_as_of IS NULL AND updated_at IS NOT NULL;

ALTER TABLE universe ADD COLUMN IF NOT EXISTS status VARCHAR(16) NOT NULL DEFAULT 'active';
COMMENT ON COLUMN universe.status IS
    '可交易状态：active / non_normal（ST、*ST、退市整理等，粗筛默认剔除）';
UPDATE universe
   SET status = 'non_normal'
 WHERE status = 'active'
   AND (name LIKE '%ST%' OR name LIKE '%退%' OR name LIKE '%退市%');

CREATE INDEX IF NOT EXISTS idx_universe_status ON universe (status);

-- 5) fund_peer_rank：区分「抓取日」与「排名数据日」 ---------------------------
ALTER TABLE fund_peer_rank ADD COLUMN IF NOT EXISTS data_as_of DATE;
COMMENT ON COLUMN fund_peer_rank.data_as_of IS
    '排名数据的统计截止日；as_of 只是抓取日。上游未给数据日时用 as_of 回填（保守）。';
UPDATE fund_peer_rank SET data_as_of = as_of WHERE data_as_of IS NULL;
