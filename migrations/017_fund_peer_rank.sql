-- ===========================================================================
-- 017_fund_peer_rank.sql  基金「全市场同类排名」缓存（同花顺）
--
-- 为什么需要这张表
-- ---------------
-- 4433 法则判的是"同类排名"：近 1 年前 40%、2/3 年与近半年前 33%。
-- 之前 `app/analysis/fund.py` 只能在**自选池内**排名 —— 池子 8 只时分母才 7，
-- 分位 0%~100% 之间只有 8 个可能取值，统计意义接近零。
-- 代码里因此设了 `MIN_POOL_SIZE = 10`，结果是 **4433 长期恒为 False**：
-- 诚实，但没用。
--
-- 同花顺 `GET /api/fund/performance/returns` 直接给
-- `rank_hyear/year/twoyear/tyear`（同类排名）与
-- `rank_total_*`（参与排名的基金总数）—— 分子分母都给全，这才是 4433 的原意。
--
-- 为什么要缓存而不是每次现查
-- -------------------------
-- 1) 该服务无 QPS 承诺，只承诺"不限累计次数、按负载动态限流"（429 / code=4001），
--    每次打开页面都打一遍等于自找限流。
-- 2) 同类排名是**周频更新**的数据，日更都嫌密。
-- 3) 断网时必须有值可降级 —— 缓存让"离线可用"这条硬约束不被破坏。
--
-- 降级口径（与项目既有"诚实标注"硬约束一致）
-- -----------------------------------------
-- 没有密钥 / 缓存过期 / 请求失败时，`screen_funds` 会退回池内排名，
-- 并在 `reasons` 里**明确写出"同类排名不可用（原因）"**。
-- 绝不允许把池内分位当成同类分位展示 —— 那是用假精确误导决策。
-- ===========================================================================

CREATE TABLE IF NOT EXISTS fund_peer_rank (
    code          VARCHAR(32)  PRIMARY KEY,
    -- 数据日期：取数当天（Asia/Shanghai）。排名本身是周频，用它算保鲜期。
    as_of         DATE         NOT NULL,

    -- 近 6 个月
    ret_6m        NUMERIC(12, 6),          -- 区间收益率（小数，0.1234 = 12.34%）
    rank_6m       INTEGER,                 -- 同类排名（1 = 最好）
    total_6m      INTEGER,                 -- 参与同类排名的基金总数
    peer_avg_6m   NUMERIC(12, 6),          -- 同类平均收益率

    -- 近 1 年
    ret_1y        NUMERIC(12, 6),
    rank_1y       INTEGER,
    total_1y      INTEGER,
    peer_avg_1y   NUMERIC(12, 6),

    -- 近 2 年
    ret_2y        NUMERIC(12, 6),
    rank_2y       INTEGER,
    total_2y      INTEGER,
    peer_avg_2y   NUMERIC(12, 6),

    -- 近 3 年
    ret_3y        NUMERIC(12, 6),
    rank_3y       INTEGER,
    total_3y      INTEGER,
    peer_avg_3y   NUMERIC(12, 6),

    source        VARCHAR(16)  NOT NULL DEFAULT 'hithink',
    fetched_at    TIMESTAMP    DEFAULT now(),
    -- 原始响应留档：同花顺还返回近一周/月/三月/五年等窗口，
    -- 将来要用不必重新请求；也便于排查"分位算错"时对齐口径。
    raw_json      TEXT,
    CONSTRAINT ck_fund_peer_rank_source CHECK (source IN ('hithink', 'manual'))
);

CREATE INDEX IF NOT EXISTS idx_fund_peer_rank_asof ON fund_peer_rank (as_of DESC);

COMMENT ON TABLE  fund_peer_rank           IS '基金全市场同类排名缓存（4433 判定用；不是推荐依据）';
COMMENT ON COLUMN fund_peer_rank.as_of     IS '取数日期：排名为周频数据，由此计算保鲜期';
COMMENT ON COLUMN fund_peer_rank.total_1y  IS '近一年参与同类排名的基金总数（即分位的分母）';
COMMENT ON COLUMN fund_peer_rank.raw_json  IS '同花顺原始响应，保留全部窗口与字段';
