import { useId } from "react";
import { BASIS_LABEL, type ReturnBasis } from "../lib/simBasis";

/**
 * 模拟仓收益率口径 Segmented（Sim / SimJournal / SimPosition 三页共用）。
 *
 * 设计规范 ADR-5：单位净值（看策略本身）与含分红（看基金赚不赚钱）会给出
 * **相反结论**（实测 009267：-0.30% vs +22.81%），所以口径切换必须常驻页头、
 * 口径名一眼可见，不能藏进设置里。
 *
 * 两个状态：
 * - `available=true`：两档都可切，数值真的来自后端两套序列；下方显示
 *   后端给的 `basis_note`（含分红 = 权益法；单位净值 = 权益 − 累计现金分红）。
 * - `available=false`：该账户没有逐日分红记录（迁移 020 前的历史行需要跑
 *   `scripts/backfill_sim_dividends.py`）。第二档 disabled 并写明原因——
 *   不做「能切换却显示同一个数字」的假控件，也不拿 0 冒充"没有分红"。
 */
export function BasisSegmented({
  value,
  onChange,
  available,
  note,
}: {
  value: ReturnBasis;
  onChange: (next: ReturnBasis) => void;
  available: boolean;
  note?: string;
}) {
  const noteId = useId();
  return (
    <div className="stack" style={{ gap: 6, marginTop: 8 }}>
      <div className="seg" role="group" aria-label="收益率口径" aria-describedby={noteId}>
        <button
          type="button"
          className={`seg-item${value === "equity" ? " active" : ""}`}
          aria-pressed={value === "equity"}
          onClick={() => onChange("equity")}
        >
          {BASIS_LABEL.equity}
        </button>
        <button
          type="button"
          className={`seg-item${value === "unit_nav" ? " active" : ""}`}
          aria-pressed={value === "unit_nav"}
          disabled={!available}
          aria-disabled={!available}
          title={
            available
              ? "剔除现金分红后的价格口径：看策略本身赚不赚钱"
              : "该账户没有逐日分红记录，暂不提供该口径"
          }
          onClick={() => {
            if (available) onChange("unit_nav");
          }}
        >
          {BASIS_LABEL.unit_nav}
        </button>
      </div>
      <div id={noteId} className="text-3" style={{ fontSize: 11, lineHeight: 1.6 }}>
        {note || (available ? "两口径数值均来自后端同一套指标公式。" : "暂无该口径说明。")}
      </div>
    </div>
  );
}
