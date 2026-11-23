# 归档目录（docs/_archive）

2026-11-23 一次整理：把「过程记录 / 已完成规格 / 一次性评审」移出 docs/ 顶层，
让 docs/ 根目录只剩仍在治理当前代码的文档。**归档 ≠ 删除**，原文逐字保留。

索引与归档规则见 [../CHARTER.md](../CHARTER.md) 附录 A。

## 2026-11/ —— 日期型评审与已完成规格

| 文件 | 内容 | 归档原因 |
| --- | --- | --- |
| domain-review-2026-10-22.md | 域级审查（四类"测试全绿但生产路径不通"） | 修复进度已由 CHARTER §6.2 承接 |
| fix-design-2026-11-11.md | 修复设计总案（F01–F09、验收矩阵） | 已全部落地，设计意图留在代码与测试里 |
| fix-design-tier-b-2026-11-13.md | Tier B 参数实验设计与否决线 | 实验完成，结论并入 CHARTER §4.2 |
| pick-logic-review-2026-11-14.md | 选股/选基逻辑审查（评分与 IC） | 结论并入 CHARTER §6.1 |
| win-rate-review-2026-11-13.md | 胜率悖论复盘 | 结论并入 CHARTER §6.1 |
| flow-audit-2026-11-17.md | 全功能流程审查（水位四类缺陷） | 缺陷已作为 R1 待修项登记 |
| upgrade-from-reference-2026-11-19.md | 27 档参数显著性复算（FWER≈75%） | 结论并入 CHARTER §4.2 |
| u3-ab-plan-2026-11-19.md | U3 A/B 计划 | 未执行，方案已被 R2 冻结取代 |
| financial-review-fixes-2026-11-20.md | 财务评审修复清单 | 修复状态并入 CHARTER §6.2 |
| plan-survivorship-and-holdout.md | 存活偏差与样本外保留方案 | 决定已写进 CHARTER §1.3/§8 |
| spec.md | 「全量池全集且最新」特性规格 | 特性已完成，验收全勾选 |
| tasks.md / checklist.md | 上述特性的任务与验收 | 同上 |

## html/ —— 原始审计报告

| 文件 | 内容 |
| --- | --- |
| system-optimization-audit-2026-11-11.html | 系统优化审查原始报告 |
| fix-design-overview-2026-11-11.html | 修复设计总览（可视化） |
| financial-review-2026-11-20.html | 财务口径评审原始报告 |
| design-system.html | 早期设计系统（已被 web/src/styles/tokens.css 与 design/design-spec.html 取代） |

## 约定

- 归档文件只读，不再修改；若结论仍有效，结论必须先写进 CHARTER 再引用。
- 旧路径若仍被代码注释引用，会在原位置保留 3–6 行的重定向桩，桩里指向这里。
- 新增日期型评审请直接写进本目录，不要再堆到 docs/ 顶层。
