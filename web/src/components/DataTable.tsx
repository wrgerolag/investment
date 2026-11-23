import { useMemo, useState, type ReactNode } from "react";

export interface Column<T> {
  key: string;
  header: ReactNode;
  align?: "left" | "right";
  numeric?: boolean;
  width?: number | string;
  sticky?: boolean;
  /** 允许换行的长文本列（依据 / 理由）。默认不换行，数字与代码保持单行。 */
  wrap?: boolean;
  cell: (row: T) => ReactNode;
  /** 允许点击表头排序；sortValue 为空时按 cell 的文本内容比较 */
  sortable?: boolean;
  sortValue?: (row: T) => number | string | null | undefined;
}

interface DataTableProps<T> {
  rows: T[];
  columns: Column<T>[];
  /** 行 key。第二个参数是行下标——字段面未定型的接口（如覆盖率明细）可能整行都没有可作 key 的字段 */
  rowKey: (row: T, index: number) => string | number;
  loading?: boolean;
  skeletonRows?: number;
  empty?: ReactNode;
  summary?: ReactNode[];
  onRowClick?: (row: T) => void;
  /** 行级状态类（研究台账 is-fail / is-inconclusive / is-pending）。默认不生效 */
  rowClassName?: (row: T) => string | undefined;
  /** 表格上方的列说明（如「未标注＝未发现问题，不代表推荐」），同时进 caption 供读屏 */
  hint?: ReactNode;
  /** 初始排序列与方向 */
  defaultSort?: { key: string; desc?: boolean };
}

type SortState = { key: string; desc: boolean } | null;

function compare(a: unknown, b: unknown): number {
  if (a == null && b == null) return 0;
  if (a == null) return 1; // 空值永远沉底，不伪装成 0
  if (b == null) return -1;
  if (typeof a === "number" && typeof b === "number") return a - b;
  return String(a).localeCompare(String(b), "zh-CN", { numeric: true });
}

/**
 * 泛型表格（设计规范 4.3 O3）：
 * sticky 表头、数字列右对齐 tabular-nums、汇总行、空态、加载骨架。
 *
 * 019 补齐三项可访问性基线：
 * * 可排序列头是真 `<button>`，带 `aria-sort`，键盘可操作；
 * * 可点击行可用 Tab 聚焦 + Enter/Space 触发（此前只有鼠标 onClick）；
 * * 排序用 ↑/↓ 而非 ▲▼，避免与「红涨绿跌」符号语义混淆。
 */
export function DataTable<T>({
  rows,
  columns,
  rowKey,
  loading = false,
  skeletonRows = 8,
  empty,
  summary,
  onRowClick,
  rowClassName,
  hint,
  defaultSort,
}: DataTableProps<T>) {
  const [sort, setSort] = useState<SortState>(
    defaultSort ? { key: defaultSort.key, desc: Boolean(defaultSort.desc) } : null,
  );

  const sorted = useMemo(() => {
    if (!sort) return rows;
    const column = columns.find((item) => item.key === sort.key);
    if (!column) return rows;
    const valueOf = column.sortValue;
    const indexed = rows.map((row, index) => ({ row, index }));
    indexed.sort((a, b) => {
      const av = valueOf ? valueOf(a.row) : column.cell(a.row);
      const bv = valueOf ? valueOf(b.row) : column.cell(b.row);
      const result = compare(av, bv);
      // 同值时按原始顺序稳定排序
      return (sort.desc ? -result : result) || a.index - b.index;
    });
    return indexed.map((item) => item.row);
  }, [rows, columns, sort]);

  const toggleSort = (key: string) => {
    setSort((prev) =>
      prev?.key === key ? { key, desc: !prev.desc } : { key, desc: true },
    );
  };

  return (
    <div className="table-wrap">
      {hint && (
        <div className="hint-line" style={{ padding: "0 12px 8px" }}>
          {hint}
        </div>
      )}
      <table className="data-table">
        {hint && <caption className="sr-only">{hint}</caption>}
        <thead>
          <tr>
            {columns.map((column) => {
              const active = sort?.key === column.key;
              return (
                <th
                  key={column.key}
                  className={[
                    column.align === "right" || column.numeric ? "num" : "",
                    column.sticky ? "sticky-col" : "",
                    column.wrap ? "cell-wrap" : "",
                  ]
                    .filter(Boolean)
                    .join(" ")}
                  style={column.width ? { width: column.width } : undefined}
                  scope="col"
                  aria-sort={active ? (sort.desc ? "descending" : "ascending") : "none"}
                >
                  {column.sortable ? (
                    <button
                      type="button"
                      className="th-sort"
                      onClick={() => toggleSort(column.key)}
                      aria-label={`按${typeof column.header === "string" ? column.header : column.key}排序`}
                    >
                      {column.header}
                      <span aria-hidden="true">{active ? (sort?.desc ? " ↓" : " ↑") : " ↕"}</span>
                    </button>
                  ) : (
                    column.header
                  )}
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody>
          {loading &&
            Array.from({ length: skeletonRows }).map((_, index) => (
              <tr key={`sk-${index}`}>
                {columns.map((column, columnIndex) => (
                  <td key={column.key} className={column.numeric ? "num" : ""}>
                    <div
                      className="skeleton"
                      style={{ height: 12, width: columnIndex === 0 ? "60%" : "70%" }}
                    />
                  </td>
                ))}
              </tr>
            ))}

          {!loading && rows.length === 0 && (
            <tr>
              <td className="empty-cell" colSpan={columns.length}>
                {empty ?? "暂无数据"}
              </td>
            </tr>
          )}

          {!loading &&
            sorted.map((row, index) => (
              <tr
                key={rowKey(row, index)}
                className={rowClassName?.(row)}
                onClick={onRowClick ? () => onRowClick(row) : undefined}
                onKeyDown={
                  onRowClick
                    ? (event) => {
                        if (event.key === "Enter" || event.key === " ") {
                          event.preventDefault();
                          onRowClick(row);
                        }
                      }
                    : undefined
                }
                tabIndex={onRowClick ? 0 : undefined}
                aria-label={onRowClick ? "查看详情，按回车打开" : undefined}
                style={onRowClick ? { cursor: "pointer" } : undefined}
              >
                {columns.map((column) => (
                  <td
                    key={column.key}
                    className={[
                      column.align === "right" || column.numeric ? "num" : "",
                      column.sticky ? "sticky-col" : "",
                      column.key === "name" ? "name-cell" : "",
                      column.wrap ? "cell-wrap" : "",
                    ]
                      .filter(Boolean)
                      .join(" ")}
                  >
                    {column.cell(row)}
                  </td>
                ))}
              </tr>
            ))}

          {!loading && rows.length > 0 && summary && (
            <tr className="sum-row">
              {columns.map((column, index) => (
                <td
                  key={column.key}
                  className={[
                    column.align === "right" || column.numeric ? "num" : "",
                    column.sticky ? "sticky-col" : "",
                    column.wrap ? "cell-wrap" : "",
                  ]
                    .filter(Boolean)
                    .join(" ")}
                >
                  {summary[index] ?? null}
                </td>
              ))}
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
