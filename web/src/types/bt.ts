/** 全市场组合回测（/api/bt/*）与可写设置（/api/settings/editable）的类型契约。 */

export interface BtPolicyInfo {
  name: string;
  asset_types: string[];
  params: Record<string, unknown>;
}

/** /api/bt/runs 的一行：bt_run 表字段 + 引擎写的 summary（指标）。 */
export type BtRunRow = Record<string, unknown>;

export interface BtEquityPoint {
  trade_date: string;
  equity: number;
  cash: number;
  market_value: number;
  positions: number;
  benchmark: number | null;
  drawdown: number | null;
}

export interface BtTradeRow {
  trade_date: string;
  code: string;
  asset_type: string;
  side: string;
  price: number;
  shares: number;
  amount: number;
  commission?: number;
  stamp_tax?: number;
  transfer_fee?: number;
  slippage_cost?: number;
  total_fee: number;
  reason?: string;
  status?: string;
  score?: number | null;
  target_weight?: number | null;
}

export interface BtBenchmarkMetrics {
  total_return?: number | null;
  cagr?: number | null;
  volatility?: number | null;
  beta?: number | null;
  alpha?: number | null;
  correlation?: number | null;
  tracking_error?: number | null;
  information_ratio?: number | null;
  excess_return?: number | null;
  start?: number | null;
  end?: number | null;
  yearly?: unknown;
}

/** /api/bt/runs/{id} 的 metrics：口径见 app/bt/report.py compute_metrics。 */
export interface BtMetrics {
  start?: string;
  end?: string;
  days?: number;
  years?: number;
  cash_start?: number;
  equity_final?: number;
  total_return?: number | null;
  cagr?: number | null;
  volatility?: number | null;
  sharpe?: number | null;
  sortino?: number | null;
  max_drawdown?: number | null;
  calmar?: number | null;
  monthly_win_rate?: number | null;
  n_months?: number;
  turnover_annual?: number | null;
  avg_positions?: number | null;
  avg_exposure?: number | null;
  n_orders?: number;
  n_filled?: number;
  n_rejected?: number;
  n_buy?: number;
  n_sell?: number;
  gross_amount?: number | null;
  total_fee?: number | null;
  fee_bps?: number | null;
  fee_bps_turnover?: number | null;
  avg_trade_amount?: number | null;
  avg_holding_days?: number | null;
  median_holding_days?: number | null;
  n_closed_lots?: number;
  yearly?: unknown;
  benchmark?: BtBenchmarkMetrics | null;
}

export interface BtRunDetail {
  meta: Record<string, unknown>;
  metrics: BtMetrics;
  equity: BtEquityPoint[];
  trades: BtTradeRow[];
  trade_count: number;
  holdings: Array<Record<string, unknown>>;
}

/** DSR 三态准入（app/analysis/bt_admission.py）。 */
export interface BtAdmission {
  execution_evidence?: string[];
  run_id: string;
  family?: string | null;
  family_rows?: number;
  n_trials?: number;
  n_trials_source?: string;
  n_years?: number | null;
  sharpe?: number | null;
  sr0?: number | null;
  dsr?: number | null;
  psr?: number | null;
  dsr_applicable?: boolean;
  max_dsr?: number | null;
  family_scope?: string;
  verdict?: string;
  verdict_label?: string;
  reasons?: string[];
  daily_t_stat?: number | null;
  thresholds?: Record<string, unknown>;
  cumulative?: Record<string, unknown>;
  trial?: { trial_id?: string; created?: boolean } | null;
}

/** 设置页可写字段的元数据（app/settings_store.py EditableField）。 */
export interface EditableField {
  key: string;
  label: string;
  group: string;
  kind: "money" | "percent" | "number" | "int" | "bool" | string;
  step: number;
  minimum: number | null;
  maximum: number | null;
  unit: string;
  help: string;
  restart_required: boolean;
}

export interface EditableSettingsPayload {
  fields: EditableField[];
  groups: string[];
  values: Record<string, number | boolean | string>;
  path: string;
  exists: boolean;
  config_path?: string | null;
  restart_required: string[];
}
