-- ===========================================================================
-- 014_news_factor.sql  事件因子的物化与"过线"标记（L4）
--
-- 1) research_trial 增加 subject：把"这条试验属于哪个因子"变成可查询的字段。
--    闸门要靠它判断"事件因子是否已经通过否决线"，不能靠 hypothesis 里的自由文本。
-- 2) news_factor：把每天的事件聚合成 -1~1 的**市场级方向因子**，供 D 账户读取。
--    物化的前提是 L1 已经判定通过——没通过就不该有第四个账户（见 PRD §10）。
-- ===========================================================================

ALTER TABLE research_trial ADD COLUMN IF NOT EXISTS subject VARCHAR(64);
CREATE INDEX IF NOT EXISTS idx_research_trial_subject ON research_trial (subject, verdict);
COMMENT ON COLUMN research_trial.subject IS '试验对象：如 news_event；闸门据此判断"该因子是否过线"';

CREATE TABLE IF NOT EXISTS news_factor (
    trade_date     DATE          NOT NULL,
    factor         VARCHAR(32)   NOT NULL,
    value          NUMERIC(8,6)  NOT NULL,
    n_events       INTEGER       NOT NULL DEFAULT 0,
    source_version VARCHAR(64)   NOT NULL,
    computed_at    TIMESTAMP     DEFAULT now(),
    CONSTRAINT pk_news_factor PRIMARY KEY (trade_date, factor, source_version),
    CONSTRAINT ck_news_factor_value CHECK (value BETWEEN -1 AND 1)
);
CREATE INDEX IF NOT EXISTS idx_news_factor_date ON news_factor (trade_date DESC);

COMMENT ON TABLE  news_factor               IS '事件因子物化（每日市场级方向，-1~1；由确定性聚合得到）';
COMMENT ON COLUMN news_factor.factor        IS '因子名：当前只有 market_dir';
COMMENT ON COLUMN news_factor.source_version IS '来源：news_event@<提示词版本>，换版本可并存，不互相覆盖';
COMMENT ON COLUMN news_factor.n_events      IS '当天参与聚合的事件条数（0 表示只有中性/无事件，不会写入）';
