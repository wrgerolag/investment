import type { ResearchTrial } from "../../types/evidence";
import { DataTable, type Column } from "../DataTable";
import { fmtDate, fmtNum } from "../../lib/format";

const VERDICT_TONE: Record<string, "green" | "red" | "amber" | "gray"> = {
  pass: "green",
  fail: "red",
  inconclusive: "amber",
  pending: "gray",
};

function asNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function asText(value: unknown): string {
  return value == null ? "" : String(value);
}

/**
 * 研究台账表。**字段以后端 result_json 的中文键为准**：
 * 评估函数（evaluate_event_factor）写进去的就是「样本天数 / IC（时序） /
 * 方向命中率 / 判定 / 说明」，前端不做键名翻译——翻译一遍就多一处能说谎的地方。
 * 提示词迭代类记录 result_json 为空对象，所有指标列显示「—」。
 */
export function ResearchTrialTable({ trials }: { trials: ResearchTrial[] }) {
  const columns: Column<ResearchTrial>[] = [
    {
      key: "name",
      header: "假设",
      cell: (row) => (
        <span title={row.notes ?? row.hypothesis}>{row.hypothesis.length > 46 ? `${row.hypothesis.slice(0, 46)}…` : row.hypothesis}</span>
      ),
    },
    { key: "subject", header: "对象", cell: (row) => row.subject ?? "—" },
    {
      key: "verdict",
      header: "结论",
      cell: (row) => {
        const result = row.result_json ?? {};
        const sample = asNumber(result["样本天数"]);
        const verdictInResult = asText(result["判定"]);
        return (
          <span>
            <span className={`badge ${VERDICT_TONE[row.verdict] ?? "gray"} xs`}>{row.verdict}</span>
            {verdictInResult && verdictInResult !== row.verdict && (
              // 结果里的判定与台账结论不一致时必须暴露出来，而不是悄悄显示其中一个
              <span className="ledger-note" title={`评估结果判定为 ${verdictInResult}，与台账结论 ${row.verdict} 不一致`}>
                结果判 {verdictInResult}
              </span>
            )}
            {row.verdict === "inconclusive" && sample != null && (
              // 样本不足是可行动信息（还差多少），不是「废案」标记
              <span className="ledger-note">样本 {sample} / 30 天</span>
            )}
          </span>
        );
      },
    },
    {
      key: "sample",
      header: "样本",
      numeric: true,
      cell: (row) => {
        const sample = asNumber((row.result_json ?? {})["样本天数"]);
        return sample == null ? "—" : `${sample} 天`;
      },
    },
    {
      key: "ic",
      header: "IC",
      numeric: true,
      cell: (row) => {
        const ic = asNumber((row.result_json ?? {})["IC（时序）"]);
        return ic == null ? "—" : fmtNum(ic, 3);
      },
    },
    {
      key: "precision",
      header: "方向命中率",
      numeric: true,
      cell: (row) => {
        const precision = asNumber((row.result_json ?? {})["方向命中率"]);
        return precision == null ? "—" : fmtPctValue(precision);
      },
    },
    { key: "created", header: "登记时间", cell: (row) => <span className="mono">{fmtDate(row.created_at)}</span> },
  ];

  return (
    <DataTable
      rows={trials}
      columns={columns}
      rowKey={(row) => row.id}
      hint="研究台账 · 否决线：precision < 0.70 砍 · |IC| < 0.03 砍 · 样本 < 30 天为 inconclusive · 闸门只认 pass"
      rowClassName={(row) =>
        row.verdict === "fail" ? "is-fail" : row.verdict === "inconclusive" ? "is-inconclusive" : row.verdict === "pending" ? "is-pending" : undefined
      }
      empty="还没有登记过试验。闸门只读这里，没有记录就不会装配 D 账户。"
    />
  );
}

/** 方向命中率是 0..1 的小数，显示成百分比。 */
function fmtPctValue(value: number): string {
  return `${(value * 100).toFixed(1)}%`;
}
