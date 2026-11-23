-- ===========================================================================
-- 023_etf_drop_redundant_none.sql  清理 ETF 遗留的 none/qfq 双键存量
--
-- 背景
-- ----
-- ETF 早期走新浪降级链路写入 `adjust='none'`（不复权），M-12 起默认 qfq。
-- 于是同一只 ETF 在同一天可能有两行（none + qfq），读路径要兜底、
-- 同步水位要分裂成两个键、按 adjust 分组的统计也会重复计数。
--
-- 为什么不能盲删（实测）
--   清理前：ETF none 38,130 行 / 13 个代码，其中 **16,074 行是 none 独有**
--   （qfq 没有这些日期）；512100 / 518800 甚至一行 qfq 都没有。
--   盲删会让这两只 ETF 历史归零、并丢掉另外 8 只的 2005~2017 年段。
--
-- 前置动作（已完成，顺序不可交换）
--   用修好的 app/data/etf_backfill.py 对这 13 只取**全历史 qfq**：
--   13/13 成功，qfq 22,303 -> 38,453 行（净增 16,150），
--   逐代码实测「none 独有行数」全部归 0，且 qfq 起点 <= 原 none 起点
--   （512100 自 2016-11-04、518800 自 2013-07-29）。
--   因此本迁移删除的每一天都已有 qfq 覆盖，**可用历史起点不会变晚**。
--
-- 删除条件（三重限定，缺一不可）
--   1) instruments.asset_type = 'etf'  —— 指数的 none 是**正确口径**，绝不能碰；
--   2) daily_bars.adjust = 'none'；
--   3) 存在同 code 同 trade_date 的 qfq 行。
--   未被覆盖的 none 行一律保留（本轮实测为 0 行，但条件仍然写在 SQL 里，
--   将来若出现新的降级写入，重跑本迁移也不会误删）。
--
-- 归档与幂等
--   整行归档到 daily_bars_none_archive（与 daily_bars 同列 + archived_at），
--   targets 排除已归档键，archived 用 RETURNING 交给 DELETE，
--   保证「归档行数 == 删除行数」，重复执行删 0 行。
--   sync_state 的 etf_daily/none 键：只删「该代码已一行 none 都不剩」的，
--   先整行归档到 sync_state_none_archive 再删；仍有 none 行的代码保留水位。
--
-- 回滚见 rollback/023_down.sql：从两张归档表整行插回
-- （ON CONFLICT DO NOTHING，不覆盖回补后的 qfq），再删归档表。
-- 整个文件由 run_migrations 包在一个事务里。
-- ===========================================================================

CREATE TABLE IF NOT EXISTS daily_bars_none_archive (
    code       VARCHAR(32)   NOT NULL,
    trade_date DATE          NOT NULL,
    open       NUMERIC(20,6),
    high       NUMERIC(20,6),
    low        NUMERIC(20,6),
    close      NUMERIC(20,6),
    volume     NUMERIC(24,2),
    amount     NUMERIC(24,2),
    pct_chg    NUMERIC(12,6),
    adjust     VARCHAR(8)    NOT NULL,
    source     VARCHAR(32),
    updated_at TIMESTAMP,
    archived_at TIMESTAMP    NOT NULL DEFAULT now(),
    PRIMARY KEY (code, trade_date, adjust)
);

COMMENT ON TABLE daily_bars_none_archive IS
    '迁移 023 被删 ETF none 行的整行台账；回滚唯一依据（不靠重新抓数还原）';

CREATE TABLE IF NOT EXISTS sync_state_none_archive (
    code            VARCHAR(32) NOT NULL,
    data_type       VARCHAR(32) NOT NULL,
    adjust          VARCHAR(8)  NOT NULL,
    last_date       DATE,
    last_success_at TIMESTAMP,
    last_error      TEXT,
    retry_count     INTEGER     NOT NULL DEFAULT 0,
    updated_at      TIMESTAMP,
    archived_at     TIMESTAMP   NOT NULL DEFAULT now(),
    PRIMARY KEY (code, data_type, adjust)
);

COMMENT ON TABLE sync_state_none_archive IS
    '迁移 023 被删 sync_state（etf_daily/none）键的整行台账；回滚按此恢复水位';

-- ① 整行归档 + 删除被 qfq 覆盖的 ETF none 行
WITH targets AS (
    SELECT b.code, b.trade_date, b.open, b.high, b.low, b.close,
           b.volume, b.amount, b.pct_chg, b.adjust, b.source, b.updated_at
    FROM daily_bars b
    JOIN instruments i ON i.code = b.code AND i.asset_type = 'etf'
    WHERE b.adjust = 'none'
      AND EXISTS (
          SELECT 1 FROM daily_bars q
          WHERE q.code = b.code AND q.trade_date = b.trade_date AND q.adjust = 'qfq'
      )
      AND NOT EXISTS (
          SELECT 1 FROM daily_bars_none_archive a
          WHERE a.code = b.code AND a.trade_date = b.trade_date AND a.adjust = b.adjust
      )
),
archived AS (
    INSERT INTO daily_bars_none_archive
        (code, trade_date, open, high, low, close, volume, amount, pct_chg, adjust, source, updated_at)
    SELECT code, trade_date, open, high, low, close, volume, amount, pct_chg, adjust, source, updated_at
    FROM targets
    ON CONFLICT (code, trade_date, adjust) DO NOTHING
    RETURNING code, trade_date, adjust
)
DELETE FROM daily_bars b
USING archived a
WHERE b.code = a.code AND b.trade_date = a.trade_date AND b.adjust = a.adjust;

-- ② 归档 + 删除「已无 none 行」的 ETF 同步水位键
WITH orphan_keys AS (
    SELECT s.code, s.data_type, s.adjust, s.last_date, s.last_success_at,
           s.last_error, s.retry_count, s.updated_at
    FROM sync_state s
    WHERE s.data_type = 'etf_daily' AND s.adjust = 'none'
      AND NOT EXISTS (
          SELECT 1 FROM daily_bars b WHERE b.code = s.code AND b.adjust = 'none'
      )
      AND NOT EXISTS (
          SELECT 1 FROM sync_state_none_archive a
          WHERE a.code = s.code AND a.data_type = s.data_type AND a.adjust = s.adjust
      )
),
archived AS (
    INSERT INTO sync_state_none_archive
        (code, data_type, adjust, last_date, last_success_at, last_error, retry_count, updated_at)
    SELECT code, data_type, adjust, last_date, last_success_at, last_error, retry_count, updated_at
    FROM orphan_keys
    ON CONFLICT (code, data_type, adjust) DO NOTHING
    RETURNING code, data_type, adjust
)
DELETE FROM sync_state s
USING archived a
WHERE s.code = a.code AND s.data_type = a.data_type AND s.adjust = a.adjust;