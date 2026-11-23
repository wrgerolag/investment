-- ===========================================================================
-- 027_universe_data_status.sql  全量池逐标的数据状态（全集语义）
--
-- 为什么需要它
-- ------------
-- 旧闸门用「覆盖率百分比」放行（ETF 50%、股票 90%），于是 1,431/1,715 = 83%
-- 也算达标——那 284 只到底是没有行情、停牌、退市，还是源没覆盖，没人知道。
-- 「全集」于是名不副实。
--
-- 新语义：池内每个标的有且只有一种确定状态：
--   ok          有可用数据（近 1 年收益 + 行情/净值日期在允许滞后内）
--   insufficient 有行情但历史不足一年，近 1 年收益天然不可得
--   suspended   最后行情落后超过阈值（停牌 / 疑似退市）
--   unlisted    源确认无证券（有代码无行情，未上市或已退市）
--   no_source   名录里存在，但净值/排行源不提供该份额（源不覆盖）
--   unknown     无法确认 → 一律不算达标，必须暴露在未确认清单里
--
-- 哪些状态落库
-- ------------
-- ok / insufficient / suspended 都能从本地数据现场推导（日线 + returns_as_of），
-- 不落库，避免状态过期。只有**源侧事实**必须落库：unlisted（源确认无行情）
-- 与 no_source（名录独有）——这类结论要带上探测时间，才能复核是不是陈年判断。
--
-- 幂等：ADD COLUMN IF NOT EXISTS；回滚见 rollback/027_down.sql。
-- ===========================================================================

ALTER TABLE universe
    ADD COLUMN IF NOT EXISTS data_status TEXT,
    ADD COLUMN IF NOT EXISTS data_status_reason TEXT,
    ADD COLUMN IF NOT EXISTS data_status_at TIMESTAMP;

COMMENT ON COLUMN universe.data_status IS
    '源侧确认的数据状态（unlisted/no_source）；ok/insufficient/suspended 由本地数据现场推导，不回写';
COMMENT ON COLUMN universe.data_status_reason IS
    '状态依据（哪个源、什么时间、返回了什么），用于复核而不是装饰';
COMMENT ON COLUMN universe.data_status_at IS
    '该状态的探测时间；现场推导的状态不写此列';
