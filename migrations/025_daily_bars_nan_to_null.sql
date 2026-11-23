-- ===========================================================================
-- 025_daily_bars_nan_to_null.sql  把 daily_bars 里的 numeric NaN 改成 NULL
--
-- 为什么是缺陷
-- ------------
-- Postgres 的 `'NaN'::numeric` **比任何数都大**：
--   * `SUM(volume)` / `AVG(volume)` 碰上一个 NaN，整组结果就是 NaN；
--   * `NaN > 0` 为真，所以「三值均 > 0」这类过滤挡不住它；
--   * 应用侧 `app/analysis/gates.py` 的 `all(v >= 0 for v in volumes[-20:])`
--     遇到 NaN 为假 -> 量能检查被静默跳过（volume_ok 保持 True）。
-- 「无数据」的正确表示是 NULL（列本来就可空），不是 NaN。
--
-- 实测范围（17,235,361 行全表逐列普查，2026-11-18 迁移前）
--   列        NaN 行数    迁移前 NULL 行数
--   volume       9,027               4
--   amount       9,027               4
--   pct_chg      9,006         860,271
--   open/high/low/close  0           0
--   含任一 NaN 的行：9,027（pct_chg 的 9,006 行是它的子集）
--   分布：全部 source='baostock' + adjust='qfq'（停牌日无成交），
--         pct_chg NaN 的日期跨度 1993-09-17 ~ 2026-11-13
--   迁移 022 的 21 个目标组内 NaN：0 行（两个迁移互不干扰）
--
-- 根因（已在代码侧修掉，防止再产生）
--   normalize_frame 用 `.map(to_float)` 把缺失转成 None，但 pandas 随后按
--   float64 推断 dtype **又把 None 变回 NaN**；frame_to_bars / frame_to_navs
--   原样透传 -> 入库成 'NaN'::numeric。现在两个出口都再过一次 to_float。
--
-- 行为影响（逐条实测，不是推断）
--   * volume/amount：零。gates._numeric_series 对 NULL 因 float(None) 抛
--     TypeError 返回 None，对 NaN 返回含 nan 的列表，两条路径最终都让
--     volume_ok=True；market_score._load_bars 用 pd.to_numeric(errors='coerce')
--     把两者都变成 NaN。
--   * pct_chg：情绪因子的**分数不变**——score_sentiment 早就用
--     `pct.notna()` 把 NaN 排除在 up/down/涨停统计之外。变的是
--     `len(frame)` 这个「样本是否够 20 只」的门槛计数：NaN 行以前能通过
--     SQL 的 `pct_chg IS NOT NULL` 凑数，却不贡献任何有效样本。
--     实测 8,690 个交易日的样本数变小（最多 277 只，2026-04-29 5194->4917），
--     其中 66 天从「>=20」跌到「<20」而改走中性分/回退——**全部落在
--     1992-05-07 ~ 1992-08-06**（早期 A 股标的极少）。这是把门槛变诚实：
--     以前不足 20 只有效样本的日子会靠 NaN 行冒充达标。
--     当前最新交易日 2026-11-17：159 -> 159，NaN 中标 0 行，无任何变化。
--   * 附带：这 9,006 行 pct_chg 变成 NULL 后，进入 scripts/backfill_pct_chg.py
--     的可回填范围（该脚本只填 `pct_chg IS NULL`）。本轮不跑回填。
--
-- 幂等：targets 只选尚未归档的行，archived 用 RETURNING 交给 UPDATE，
-- 重复执行改 0 行。回滚见 rollback/025_down.sql（按归档逐列还原 NaN）。
-- 整个文件由 run_migrations 包在一个事务里。
-- ===========================================================================

CREATE TABLE IF NOT EXISTS daily_bars_nan_archive (
    code        VARCHAR(32) NOT NULL,
    trade_date  DATE        NOT NULL,
    adjust      VARCHAR(8)  NOT NULL,
    nan_columns TEXT        NOT NULL,
    archived_at TIMESTAMP   NOT NULL DEFAULT now(),
    PRIMARY KEY (code, trade_date, adjust)
);

COMMENT ON TABLE daily_bars_nan_archive IS
    '迁移 025 的被改行台账（numeric NaN → NULL）；记录哪些列原本是 NaN，回滚唯一依据';
COMMENT ON COLUMN daily_bars_nan_archive.nan_columns IS
    '原值为 NaN 的列名，逗号分隔（如 volume,amount）';

WITH targets AS (
    SELECT code, trade_date, adjust,
           concat_ws(',',
               CASE WHEN volume  = 'NaN'::numeric THEN 'volume'  END,
               CASE WHEN amount  = 'NaN'::numeric THEN 'amount'  END,
               CASE WHEN open    = 'NaN'::numeric THEN 'open'    END,
               CASE WHEN high    = 'NaN'::numeric THEN 'high'    END,
               CASE WHEN low     = 'NaN'::numeric THEN 'low'     END,
               CASE WHEN close   = 'NaN'::numeric THEN 'close'   END,
               CASE WHEN pct_chg = 'NaN'::numeric THEN 'pct_chg' END
           ) AS nan_columns
    FROM daily_bars
    WHERE volume = 'NaN'::numeric OR amount = 'NaN'::numeric
       OR open = 'NaN'::numeric OR high = 'NaN'::numeric
       OR low = 'NaN'::numeric OR close = 'NaN'::numeric
       OR pct_chg = 'NaN'::numeric
),
unarchived AS (
    SELECT t.* FROM targets t
    WHERE NOT EXISTS (
        SELECT 1 FROM daily_bars_nan_archive a
        WHERE a.code = t.code AND a.trade_date = t.trade_date AND a.adjust = t.adjust
    )
),
archived AS (
    INSERT INTO daily_bars_nan_archive (code, trade_date, adjust, nan_columns)
    SELECT code, trade_date, adjust, nan_columns FROM unarchived
    ON CONFLICT (code, trade_date, adjust) DO NOTHING
    RETURNING code, trade_date, adjust
)
UPDATE daily_bars b
SET volume  = CASE WHEN b.volume  = 'NaN'::numeric THEN NULL ELSE b.volume  END,
    amount  = CASE WHEN b.amount  = 'NaN'::numeric THEN NULL ELSE b.amount  END,
    open    = CASE WHEN b.open    = 'NaN'::numeric THEN NULL ELSE b.open    END,
    high    = CASE WHEN b.high    = 'NaN'::numeric THEN NULL ELSE b.high    END,
    low     = CASE WHEN b.low     = 'NaN'::numeric THEN NULL ELSE b.low     END,
    close   = CASE WHEN b.close   = 'NaN'::numeric THEN NULL ELSE b.close   END,
    pct_chg = CASE WHEN b.pct_chg = 'NaN'::numeric THEN NULL ELSE b.pct_chg END,
    updated_at = now()
FROM archived a
WHERE b.code = a.code AND b.trade_date = a.trade_date AND b.adjust = a.adjust;