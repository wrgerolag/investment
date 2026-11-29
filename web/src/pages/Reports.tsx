import { useState, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { AsyncBlock } from "../components/AsyncBlock";
import { EmptyState } from "../components/States";
import { Badge } from "../components/Badge";
import { useToast } from "../components/Toast";
import { fmtDate } from "../lib/format";
import { SNAPSHOT_MODE } from "../lib/snapshot";
import { ClosingReport } from "../components/ClosingReport";


/**
 * 零依赖的轻量 Markdown 渲染：只处理日报**实际用到**的语法，绝不引入外部库
 * （项目硬约束：离线可用、零外部依赖）。
 *
 * 日报内容实测用到的结构（2026-11-16 报告统计）：
 *   标题 13 行、列表 255 行、表格 32 行、引用块 31 行、分隔线 1 行。
 * 旧实现只认 h1/h2 与 `- ` 列表，于是**表格整块显示成 `| 因子 | 得分 |`、
 * 引用块显示成 `> 生成时间…`**，正文看起来像没渲染完的源码。
 */

/** 行内：`**粗体**` 与 `` `代码` ``（命令、口径名在日报里很常见）。 */
function inline(text: string): ReactNode[] {
  return text
    .split(/(\*\*[^*]+\*\*|`[^`]+`)/g)
    .filter(Boolean)
    .map((part, index) => {
      if (part.startsWith("**") && part.endsWith("**")) {
        return <strong key={index}>{part.slice(2, -2)}</strong>;
      }
      if (part.startsWith("`") && part.endsWith("`")) {
        return (
          <code key={index} className="mono" style={{ fontSize: "0.92em" }}>
            {part.slice(1, -1)}
          </code>
        );
      }
      return <span key={index}>{part}</span>;
    });
}

type Block =
  | { kind: "h1" | "h2" | "h3"; text: string }
  | { kind: "p"; text: string }
  | { kind: "list"; ordered: boolean; items: string[] }
  | { kind: "quote"; lines: string[] }
  | { kind: "table"; head: string[]; rows: string[][] }
  | { kind: "hr" }
  | { kind: "gap" };

/** `| a | b |` → ["a","b"]（去掉首尾的空单元格）。 */
function cells(line: string): string[] {
  return line
    .replace(/^\|/, "")
    .replace(/\|$/, "")
    .split("|")
    .map((cell) => cell.trim());
}

/** 表格分隔行：`| --- | :---: |`。 */
function isTableSeparator(line: string): boolean {
  return /^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?$/.test(line.trim());
}

function parseBlocks(content: string): Block[] {
  const lines = content.split("\n");
  const blocks: Block[] = [];
  let i = 0;

  while (i < lines.length) {
    const raw = lines[i].trimEnd();
    const text = raw.trim();

    if (!text) {
      blocks.push({ kind: "gap" });
      i += 1;
      continue;
    }
    if (text === "---" || text === "***") {
      blocks.push({ kind: "hr" });
      i += 1;
      continue;
    }
    if (text.startsWith("### ")) {
      blocks.push({ kind: "h3", text: text.slice(4) });
      i += 1;
      continue;
    }
    if (text.startsWith("## ")) {
      blocks.push({ kind: "h2", text: text.slice(3) });
      i += 1;
      continue;
    }
    if (text.startsWith("# ")) {
      blocks.push({ kind: "h1", text: text.slice(2) });
      i += 1;
      continue;
    }
    // 表格：`|` 开头，且下一行是分隔行（不要求，兼容无表头的表）
    if (text.startsWith("|")) {
      const head = cells(text);
      const rows: string[][] = [];
      i += 1;
      if (i < lines.length && isTableSeparator(lines[i])) i += 1;
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        rows.push(cells(lines[i].trim()));
        i += 1;
      }
      blocks.push({ kind: "table", head, rows });
      continue;
    }
    // 引用块（可跨多行，块内允许 `- ` 子列表）
    if (text.startsWith(">")) {
      const quote: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        quote.push(lines[i].trim().replace(/^>\s?/, ""));
        i += 1;
      }
      blocks.push({ kind: "quote", lines: quote });
      continue;
    }
    // 无序列表：连续的 `- ` / `* ` 合成一个 <ul>
    if (/^[-*]\s+/.test(text)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^[-*]\s+/, ""));
        i += 1;
      }
      blocks.push({ kind: "list", ordered: false, items });
      continue;
    }
    // 有序列表
    if (/^\d+\.\s+/.test(text)) {
      const items: string[] = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^\d+\.\s+/, ""));
        i += 1;
      }
      blocks.push({ kind: "list", ordered: true, items });
      continue;
    }

    blocks.push({ kind: "p", text });
    i += 1;
  }
  return blocks;
}

function MarkdownBlocks({ content }: { content: string }) {
  return (
    <div className="stack" style={{ gap: 6, fontSize: 13, lineHeight: "21px", color: "var(--text-secondary)" }}>
      {parseBlocks(content).map((block, index) => {
        switch (block.kind) {
          case "h1":
            return (
              <h2 key={index} style={{ fontSize: 17, margin: "10px 0 0", color: "var(--text-primary)" }}>
                {inline(block.text)}
              </h2>
            );
          case "h2":
            return (
              <h3 key={index} style={{ fontSize: 15, margin: "10px 0 0", color: "var(--text-primary)" }}>
                {inline(block.text)}
              </h3>
            );
          case "h3":
            return (
              <h4 key={index} style={{ fontSize: 13.5, margin: "8px 0 0", color: "var(--text-primary)" }}>
                {inline(block.text)}
              </h4>
            );
          case "hr":
            return <hr key={index} className="md-hr" />;
          case "gap":
            return <div key={index} style={{ height: 4 }} />;
          case "list":
            return block.ordered ? (
              <ol key={index} className="md-list">
                {block.items.map((item, itemIndex) => (
                  <li key={itemIndex}>{inline(item)}</li>
                ))}
              </ol>
            ) : (
              <ul key={index} className="md-list">
                {block.items.map((item, itemIndex) => (
                  <li key={itemIndex}>{inline(item)}</li>
                ))}
              </ul>
            );
          case "quote":
            return (
              <blockquote key={index} className="md-quote">
                {block.lines.map((line, lineIndex) => {
                  const trimmed = line.trim();
                  if (!trimmed) return null;
                  if (/^[-*]\s+/.test(trimmed)) {
                    return (
                      <div key={lineIndex} className="md-quote-li">
                        • {inline(trimmed.replace(/^[-*]\s+/, ""))}
                      </div>
                    );
                  }
                  return <div key={lineIndex}>{inline(trimmed)}</div>;
                })}
              </blockquote>
            );
          case "table":
            return (
              <div key={index} className="md-table-wrap">
                <table className="md-table">
                  <thead>
                    <tr>
                      {block.head.map((cell, cellIndex) => (
                        <th key={cellIndex}>{inline(cell)}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {block.rows.map((row, rowIndex) => (
                      <tr key={rowIndex}>
                        {row.map((cell, cellIndex) => (
                          <td key={cellIndex}>{inline(cell)}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            );
          default:
            return (
              <p key={index} style={{ margin: 0 }}>
                {inline(block.text)}
              </p>
            );
        }
      })}
    </div>
  );
}

function MarkdownBody({ content }: { content: string }) {
  return (
    <>
      <MarkdownBlocks content={content} />
      <details style={{ marginTop: 12 }}>
        <summary className="link-sm" style={{ cursor: "pointer", fontSize: 12 }}>
          查看叙述原文（Markdown 源码）
        </summary>
        <pre className="mono" style={{ fontSize: 11, whiteSpace: "pre-wrap", marginTop: 8 }}>
          {content}
        </pre>
      </details>
    </>
  );
}

export function Reports() {
  const [params] = useSearchParams();
  const archived = SNAPSHOT_MODE || params.get("view") === "archive";
  const asset = params.get("asset") === "stock" ? "stock" : "etf";
  return <>
    <header className="page-head">
      <h1 className="page-title">报告</h1>
      {!SNAPSHOT_MODE && <nav className="segment-nav" aria-label="报告类型">
        <Link to={`?asset=${asset}`} aria-current={archived ? undefined : "page"}>收盘操作</Link>
        <Link to={`?view=archive&asset=${asset}`} aria-current={archived ? "page" : undefined}>市场简报归档</Link>
      </nav>}
    </header>
    {archived ? <MarketReportArchive /> : <ClosingReport />}
  </>;
}

function MarketReportArchive() {
  const freshness = useFreshness();
  const toast = useToast();
  const queryClient = useQueryClient();
  const list = useQuery({ queryKey: ["reports"], queryFn: () => api.reports(120), staleTime: 5 * 60_000 });
  const items = list.data?.items ?? [];
  const [selected, setSelected] = useState<string>("");
  const activeDate = selected || items[0]?.trade_date || "";
  // 只有真正写入了「今日要点」叙述段（narrative_md 非空）才算 AI 生成；
  // 纯程序日报不能挂「AI 生成」徽章（失实）。缺失一律按「无 AI 要点」诚实标注。
  const hasNarrative = items.find((it) => it.trade_date === activeDate)?.has_narrative ?? false;

  const detail = useQuery({
    queryKey: ["report", activeDate],
    queryFn: () => api.reportByDate(activeDate),
    enabled: Boolean(activeDate),
    staleTime: 24 * 3600_000,
  });

  // 生成「今日要点」：没启用大模型时后端直接 409，前端把原话显示出来，不做假成功
  const narrate = useMutation({
    mutationFn: () => api.narrateReport(activeDate, true),
    onSuccess: (payload) => {
      toast.push({
        tone: "success",
        message:
          // 后端 narrative status 只有 saved / unchanged / rejected / unavailable /
          // no_report / error；旧版判断的 "kept_previous" 从不出现。
          payload.status === "unchanged"
            ? "沿用已有叙述（事实没变就不重复调用模型）。"
            : payload.status === "saved"
              ? "今日要点已写进日报正文。"
              : `叙述未写入（${payload.status}）：请查看下方原因，不要当作已生成。`,
      });
      void queryClient.invalidateQueries({ queryKey: ["report", activeDate] });
      void queryClient.invalidateQueries({ queryKey: ["reports"] });
    },
    onError: (error: Error) => toast.push({ tone: "error", message: error.message }),
  });
  const content =
    (detail.data as { content_md?: string } | null)?.content_md ??
    (activeDate && items[0]?.trade_date === activeDate ? (list.data?.latest as { content_md?: string } | null)?.content_md : "") ??
    "";

  return (
    <>
      <FreshnessBanner freshness={freshness.data} onRefresh={() => void list.refetch()} refreshing={list.isFetching} />
      <div className="grid-side reports-workspace">
        <aside className="col">
          <section className="card">
            <div className="card-head">
              <h2 className="card-title">归档日期</h2><span className="card-sub">{items.length} 份</span>
            </div>
            <div className="card-body" style={{ padding: "8px 10px" }}>
              <AsyncBlock isLoading={list.isLoading} isError={list.isError} error={list.error} isEmpty={items.length === 0} empty="还没有日报。" skeletonRows={5}>
                <label className="archive-picker">归档日期 <select className="select" value={activeDate}
                  onChange={(event) => setSelected(event.target.value)}>
                  {items.map((item) => <option key={item.trade_date} value={item.trade_date}>{fmtDate(item.trade_date)}</option>)}
                </select></label>
                <ul className="evt-list archive-date-list" role="list" style={{ border: 0 }}>
                  {items.map((item) => (
                    <li key={item.trade_date}>
                      <button
                        type="button"
                        className="evt-row report-date"
                        aria-current={item.trade_date === activeDate ? "date" : undefined}
                        style={{
                          gridTemplateColumns: "1fr",
                          minHeight: 34,
                          width: "100%",
                          background: item.trade_date === activeDate ? "var(--brand-50)" : "transparent",
                          border: 0,
                          cursor: "pointer",
                          textAlign: "left",
                        }}
                        onClick={() => setSelected(item.trade_date)}
                      >
                        <span className="mono" style={{ fontSize: 12 }}>
                          {fmtDate(item.trade_date)}
                          {item.has_narrative ? " · 要点" : ""}
                        </span>
                      </button>
                    </li>
                  ))}
                </ul>
              </AsyncBlock>
            </div>
          </section>
        </aside>

        <div className="col">
          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">市场简报 · {fmtDate(activeDate)}</h2>
                {hasNarrative && <Badge tone="blue">含已校验的今日要点</Badge>}
              </div>
              <button type="button" className="btn secondary" onClick={() => narrate.mutate()}
                disabled={!activeDate || narrate.isPending}>
                {narrate.isPending ? "正在生成…" : "生成今日要点"}
              </button>
            </div>
            <div className="card-body">
              {!activeDate ? (
                <EmptyState title="还没有日报" desc="运行 afc report 生成第一份日报后，这里可以逐日回看。" />
              ) : (
                <AsyncBlock
                  isLoading={detail.isLoading}
                  isError={detail.isError}
                  error={detail.error}
                  isEmpty={!content}
                  skeletonHeight={240}
                  empty="这份日报没有正文内容。"
                >
                  <div className="report-document"><MarkdownBody content={content} /></div>
                </AsyncBlock>
              )}
            </div>
          </section>
        </div>
      </div>
    </>
  );
}
