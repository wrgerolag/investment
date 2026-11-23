-- ===========================================================================
-- 013_fund_profile.sql  基金资料核查（L2）：申购状态 / 规模 / 成立日 / 经理 / 持有期
--
-- 为什么这块**不用大模型**
-- -----------------------
-- 大模型对"这只基金**今天**是不是暂停申购"没有可靠知识：它的答案来自训练语料，
-- 而不是今天的公告。凭记忆回答等于编造。L2 要挡的是**硬失败**（买不进、清盘、
-- 封闭期内卖不掉），所以事实必须来自**数据源**（akshare 的申购状态快照 +
-- 基金基本概况），而不是模型。
--
-- 判决口径：
--   * 只有数据源给出的事实才允许判 `blocked`（真的买不进/卖不出）；
--   * 任何推断、缺失、过期，一律降级为 `warn`（提示人工确认，不阻断）。
-- ===========================================================================

CREATE TABLE IF NOT EXISTS fund_profile (
    code             VARCHAR(32)   PRIMARY KEY,
    name             VARCHAR(128),
    fund_type        VARCHAR(64),
    company          VARCHAR(128),
    manager          VARCHAR(128),
    scale_cny        NUMERIC(20,2),          -- 规模（元）
    inception_date   DATE,
    purchase_status  VARCHAR(16)   NOT NULL DEFAULT 'unknown',
    redeem_status    VARCHAR(16),
    daily_limit_cny  NUMERIC(24,2),          -- 日累计限定金额；NULL=不限
    min_purchase_cny NUMERIC(20,2),          -- 购买起点
    fee_rate         NUMERIC(12,6),          -- 申购费率（%）
    lock_days        INTEGER       NOT NULL DEFAULT 0,
    source           VARCHAR(16)   NOT NULL DEFAULT 'akshare',
    fetched_at       TIMESTAMP     DEFAULT now(),
    raw_json         TEXT,
    CONSTRAINT ck_fund_profile_status CHECK (purchase_status IN ('open', 'limited', 'suspended', 'unknown')),
    CONSTRAINT ck_fund_profile_source CHECK (source IN ('akshare', 'manual'))
);
CREATE INDEX IF NOT EXISTS idx_fund_profile_status ON fund_profile (purchase_status);
CREATE INDEX IF NOT EXISTS idx_fund_profile_fetched ON fund_profile (fetched_at DESC);

COMMENT ON TABLE  fund_profile                 IS '基金资料快照（数据源事实，用于执行可行性闸门；不是推荐依据）';
COMMENT ON COLUMN fund_profile.purchase_status IS 'open 开放申购 / limited 限大额 / suspended 暂停申购 / unknown 未知';
COMMENT ON COLUMN fund_profile.daily_limit_cny IS 'akshare 用 1e11 表示"无限制"，入库时归一为 NULL';
COMMENT ON COLUMN fund_profile.lock_days       IS '从基金名称解析的最短持有天数（复用 holding_period 的规则）';
COMMENT ON COLUMN fund_profile.source          IS 'akshare 数据源 / manual 人工录入；模型推测不进入这张表';
