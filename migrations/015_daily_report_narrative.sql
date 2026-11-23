-- ===========================================================================
-- 015_daily_report_narrative.sql  日报叙述层落库（L3 收尾）
--
-- 背景：`afc llm narrate` 只把当日说明打印在终端，第二天什么都没留下。
-- 于是"每天读原始台账"这件事一点都没省——叙述必须**和日报存在一起**，
-- 打开日报就能看到，而不是再跑一条命令。
--
-- 三个字段的分工：
--   narrative_md   渲染好的 Markdown 段落（直接进 content_md，也单独留存）
--   narrative_json 记录本身：ok / 原因 / 违规数字 / 模型 / 提示词版本 / 事实指纹
--   narrative_at   生成时间（与日报生成时间可能不同：可以事后补生成）
--
-- 为什么叙述**不写进 content_json**：
--   content_json 是叙述的**输入**。叙述一旦进去，下次生成就变成"引用自己写的数字"，
--   数字守卫会失真（它只能校验"输出数字 ⊆ 输入数字"，而输入里已经有上次的输出）。
--   事实与表述必须分开存——这是守卫能成立的前提。
-- ===========================================================================

ALTER TABLE daily_reports ADD COLUMN IF NOT EXISTS narrative_md  TEXT;
ALTER TABLE daily_reports ADD COLUMN IF NOT EXISTS narrative_json TEXT;
ALTER TABLE daily_reports ADD COLUMN IF NOT EXISTS narrative_at  TIMESTAMP;

COMMENT ON COLUMN daily_reports.narrative_md   IS '当日说明（Markdown 段落）；空表示没有可用叙述（未启用/被守卫拒绝）';
COMMENT ON COLUMN daily_reports.narrative_json IS '叙述记录：ok/reason/violations/model/prompt_version/facts_sha/generated_at';
COMMENT ON COLUMN daily_reports.narrative_at   IS '叙述写入时间（可能与日报生成时间不同：允许事后补生成）';
