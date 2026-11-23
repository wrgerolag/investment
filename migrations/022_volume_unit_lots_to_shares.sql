-- ===========================================================================
-- 022_volume_unit_lots_to_shares.sql  存量成交量归一：东财系「手」→ 库内契约「股/份」
--
-- 为什么是修 bug 而不是新增口径
-- ----------------------------
-- 库内唯一单位由 schema 声明：daily_bars.volume 注释「成交量（股/份）」
-- （app/models.py）。东财系接口（ak.stock_zh_a_hist / ak.fund_etf_hist_em /
-- ak.index_zh_a_hist / ef.stock.get_quote_history / ef.fund.get_quote_history）
-- 返回的是**手**（1 手 = 100 股，ETF 为 100 份），直接入库违反既有契约。
-- 新浪/腾讯兜底（stock_zh_a_daily / fund_etf_hist_sina / stock_zh_index_daily）
-- 实测已是股/份，**再乘 100 就是把正确数据改错**，所以适配层按接口换算，
-- 本迁移也只归一「按代码判定为手」的序列。
--
-- 判据：按 (source, code) 的 min_ratio = MIN(amount / (volume * close))
-- ------------------------------------------------------------------
-- 逐行阈值不可用：qfq 行的 close 是复权价、amount/volume 是原始值，复权因子
-- 会把比值放大（实测逐行 [50,150] 命中 34,392 行，其中 000002 等 7 个代码的
-- 1,111 行其实是股）。前复权把**最后一个交易日**锚定到原价（因子=1），
-- 所以一个序列里的**最小**比值就是单位指示器：股≈1，手≈100。
-- 本机存量普查（daily_bars 17,235,361 行）分桶：
--   min_ratio < 2      242 个代码 / 860,251 行  -> 股/份，不动
--   2 ~ 50               0 个代码 /       0 行  -> 无存疑
--   50 ~ 150            21 个代码 /  62,029 行  -> 手，×100
--   >= 150               0 个代码 /       0 行  -> 无存疑
-- 跨源硬证据：510300 的 2,129 行 akshare 与 baostock 同日重叠，比值恒为
-- 0.010000、成交额逐日完全相同。判据在 SQL 内**动态计算**，不写死代码清单，
-- 测试库/其它环境同样适用。
--
-- 幂等与可回滚
-- ------------
-- 单条语句内完成「归档原值 + 更新」：targets 只选**尚未归档**的行，
-- archived 用 RETURNING 把本次真正归档的行交给 UPDATE，因此
--   * 归档行数 == 被改行数（逐行可对账）；
--   * 重复执行时 targets 为空 -> 改 0 行，不会二次放大；
--   * 回滚按归档表还原 old_volume（rollback/022_down.sql），
--     **不靠「除以 100」反推**——那会误伤本来就是股的行。
-- 整个文件由 run_migrations 包在一个事务里，归档与更新要么都成功要么都不发生。
-- ===========================================================================

CREATE TABLE IF NOT EXISTS daily_bars_volume_archive (
    code        VARCHAR(32)   NOT NULL,
    trade_date  DATE          NOT NULL,
    adjust      VARCHAR(8)    NOT NULL,
    old_volume  NUMERIC(24, 2),
    archived_at TIMESTAMP     NOT NULL DEFAULT now(),
    PRIMARY KEY (code, trade_date, adjust)
);

COMMENT ON TABLE daily_bars_volume_archive IS
    '迁移 022 的被改行原值台账（成交量手→股/份）；回滚唯一依据，不靠反向判据';
COMMENT ON COLUMN daily_bars_volume_archive.old_volume IS
    '换算前的 daily_bars.volume 原值（单位：手）；NULL 表示原值就是 NULL';

WITH lots_groups AS (
    SELECT source, code
    FROM daily_bars
    WHERE volume > 0 AND amount > 0 AND close > 0
    GROUP BY source, code
    HAVING MIN(amount / (volume * close)) BETWEEN 50 AND 150
),
targets AS (
    SELECT b.code, b.trade_date, b.adjust, b.volume AS old_volume
    FROM daily_bars b
    JOIN lots_groups g
      ON b.code = g.code AND b.source IS NOT DISTINCT FROM g.source
    WHERE b.volume > 0 AND b.amount > 0 AND b.close > 0
      AND NOT EXISTS (
          SELECT 1 FROM daily_bars_volume_archive a
          WHERE a.code = b.code AND a.trade_date = b.trade_date AND a.adjust = b.adjust
      )
),
archived AS (
    INSERT INTO daily_bars_volume_archive (code, trade_date, adjust, old_volume)
    SELECT code, trade_date, adjust, old_volume FROM targets
    ON CONFLICT (code, trade_date, adjust) DO NOTHING
    RETURNING code, trade_date, adjust
)
UPDATE daily_bars b
SET volume = b.volume * 100,
    updated_at = now()
FROM archived a
WHERE b.code = a.code AND b.trade_date = a.trade_date AND b.adjust = a.adjust;