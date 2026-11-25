/**
 * 操作台（/api/actions）的类型契约。
 *
 * 目录、参数定义与运行状态全部由后端给出（app/web/api_actions.py），
 * 前端只按 kind 渲染表单，新增动作不需要改这里的类型。
 */

/** 参数控件类型：bool=checkbox，select=<select>，int/money=<input type="number">，date=<input type="date">，text=<input type="text"> */
export type ActionParamKind = "text" | "date" | "int" | "money" | "bool" | "select";

export interface ActionParamSpec {
  name: string;
  label: string;
  kind: ActionParamKind;
  /** 初始值：bool 是布尔，int/money 是数字，text/date/select 是字符串；没有默认值则缺省 */
  default?: string | number | boolean;
  /** 必填（缺省 = 不必填） */
  required?: boolean;
  help?: string;
  /** kind=select 的候选值 */
  options?: string[];
}

export interface ActionInfo {
  key: string;
  group: string;
  label: string;
  description: string;
  /** true = 分钟级长任务，卡片上标注耗时 */
  long: boolean;
  /** 没有参数的动作是 [] */
  params: ActionParamSpec[];
}

export interface ActionCatalog {
  actions: ActionInfo[];
  /** 分组顺序（后端固定：数据 / ETF 条件单 / 模拟仓 / 回测） */
  groups: string[];
}

export type ActionState = "idle" | "running" | "done" | "error";

/** 全局单例执行器的快照：同一时刻只会有一个动作在跑，只保留最近一次结果。 */
export interface ActionStatus {
  /** 空闲时是 null */
  job_id: string | null;
  key: string | null;
  label: string | null;
  state: ActionState;
  started_at: string | null;
  finished_at: string | null;
  /** 这次运行提交的参数（原样回显） */
  params: Record<string, unknown>;
  /** 任意 JSON；ETF 条件单是 { text: "多行文本" } */
  result: unknown;
  error: string | null;
}
