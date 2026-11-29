import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../lib/api";
import type { FactorMeta, FactorStatus, Gate, NewsItem } from "../types/evidence";
import { FACTOR_STATUS_TEXT } from "../types/evidence";
import { useFreshness } from "../hooks/useFreshness";
import { useNewsJob } from "../hooks/useSyncJob";
import { useToast } from "../components/Toast";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { KpiCard } from "../components/KpiCard";
import { Badge } from "../components/Badge";
import { Modal } from "../components/Modal";
import { ErrorState, EmptyState } from "../components/States";
import { InlineError } from "../components/AsyncBlock";
import { EventFactorCard } from "../components/evidence/EventFactorCard";
import { FactorSeriesChart } from "../components/evidence/FactorSeriesChart";
import { EventList } from "../components/evidence/EventRow";
import { GateCard } from "../components/evidence/GateCard";
import { fmtDate, fmtDateTime, fmtNum } from "../lib/format";


const ENTITY_LABEL: Record<string, string> = {
  name: "名称", code: "代码", type: "类型", entity_type: "实体类型",
  role: "角色", sentiment: "情感", direction: "方向", weight: "权重",
  industry: "行业", ticker: "证券代码", mention: "提及",
};

/** 后端 /api/news/events/{id} 返回的 entities 结构不固定，按中文键值展示，不做猜测。 */
function EntityList({ items }: { items: unknown[] }) {
  if (items.length === 0) {
    return <div className="hint-line">未抽取到实体（不等于「没有相关实体」）。</div>;
  }
  return (
    <ul className="hint-line" style={{ margin: 0, paddingLeft: 16 }}>
      {items.map((item, index) => {
        const text =
          item && typeof item === "object"
            ? Object.entries(item as Record<string, unknown>)
                .filter(([, value]) => value != null && value !== "")
                .map(([key, value]) => `${ENTITY_LABEL[key] ?? key} ${String(value)}`)
                .join(" · ") || JSON.stringify(item)
            : String(item);
        return <li key={index}>{text}</li>;
      })}
    </ul>
  );
}

const CATEGORIES = ["全部", "宏观", "市场", "政策", "行业", "公司", "海外"];

/** 每页条数：后端上限 200；100 大约是一天半的新闻量，翻页不必太频繁 */
const NEWS_PAGE_SIZE = 100;

/**
 * 消息流空态文案：**四种"没有"必须分开说**。
 * 以前统一写成"今天没有值得入因子的事件，是正向结果"，
 * 而实际状态往往是"抽取根本没跑"——那是谎报，不是诚实标注。
 */
function streamEmptyText(
  status: FactorStatus | undefined,
  meta: FactorMeta | null,
): { title: string; desc: string } {
  const day = meta?.target_date ?? "当天";
  switch (status) {
    case "not_fetched":
      return {
        title: `${day} 一条新闻都没入库`,
        desc: "点上方「立即刷新数据」，或运行 afc news fetch。实时源只给最新 N 条，错过一天就永久少一天。",
      };
    case "not_extracted":
      return {
        title: `新闻已入库 ${meta?.news_count ?? 0} 条，事件尚未抽取`,
        desc: `抽取要调用大模型、按条计费，所以不自动跑。运行 afc llm news-extract --date ${day}（谷时单价减半）。`,
      };
    case "few_events":
      return {
        title: `${day} 只抽出 ${meta?.event_count ?? 0} 条事件`,
        desc: `少于 ${meta?.min_events_per_day ?? 2} 条不成因子——单条事件的因子恒等于 ±1.0，那是样本残缺，不是"今天中性"。`,
      };
    case "no_events":
      return {
        title: "事件已抽取，因子还没物化",
        desc: "运行 afc llm factor build 把事件聚合成当日因子（确定性计算，不花钱）。",
      };
    default:
      return {
        title: "消息流为空",
        desc: "库里一条新闻都没有：先运行 afc news fetch。",
      };
  }
}

function EvalCard({
  evalQuery,
  onReevaluate,
}: {
  evalQuery: ReturnType<typeof useQuery<Awaited<ReturnType<typeof api.factorEval>>>>;
  onReevaluate: () => void;
}) {
  const data = evalQuery.data;
  if (evalQuery.isLoading) {
    return (
      <section className="card">
        <div className="card-body">
          <div className="skeleton" style={{ height: 120 }} />
        </div>
      </section>
    );
  }
  if (evalQuery.isError) {
    return (
      <section className="card">
        <div className="card-body">
          <ErrorState message={(evalQuery.error as Error).message} onRetry={onReevaluate} />
        </div>
      </section>
    );
  }
  if (!data) return null;

  const verdictTone =
    data.verdict === "pass" ? "green" : data.verdict === "fail" ? "red" : data.verdict === "pending" ? "gray" : "amber";

  return (
    <section className="card">
      <div className="card-head">
        <div>
          <h2 className="card-title">评估口径</h2>
          <div className="card-sub">否决线在动手前写死，不事后调整</div>
        </div>
        <Badge tone={verdictTone}>{data.verdict}</Badge>
      </div>
      <div className="card-body stack" style={{ gap: 8 }}>
        <div className="row-between">
          <span className="text-3" style={{ fontSize: 12 }}>时序 IC</span>
          <span className="tnum">
            {data.ic != null ? fmtNum(data.ic, 3) : "—"}
            <span className="text-3" style={{ fontSize: 11, marginLeft: 6 }}>
              t {data.t != null ? fmtNum(data.t, 2) : "—"} · p {data.p != null ? fmtNum(data.p, 3) : "—"}
            </span>
          </span>
        </div>
        <div className="row-between">
          <span className="text-3" style={{ fontSize: 12 }}>事件 precision</span>
          <span className="tnum">
            {data.precision != null ? fmtNum(data.precision, 2) : "—"}
            <span className="text-3" style={{ fontSize: 11, marginLeft: 6 }}>
              / 标注 {data.labeled_count != null ? data.labeled_count : "—"} 条
            </span>
          </span>
        </div>
        <div className="row-between">
          <span className="text-3" style={{ fontSize: 12 }}>样本天数</span>
          <span className="tnum">
            {data.sample_days} / {data.thresholds.min_sample_days} 天
          </span>
        </div>
        {data.sample_days < data.thresholds.min_sample_days && (
          <div className="weak-note">
            <span aria-hidden="true">!</span>
            <span>样本 {data.sample_days} / {data.thresholds.min_sample_days} 天，结论不可用，不建议进入任何决策。</span>
          </div>
        )}
        {data.reasons.length > 0 && (
          <ul className="hint-line" style={{ margin: 0, paddingLeft: 16 }}>
            {data.reasons.map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        )}
        <div className="divider" />
        <div className="hint-line">
          否决线：precision &lt; {data.thresholds.precision_min.toFixed(2)} 砍 · |IC| &lt;{" "}
          {data.thresholds.ic_min.toFixed(2)} 砍 · p ≥ {data.thresholds.p_max.toFixed(2)} 视为运气 · 样本 &lt;{" "}
          {data.thresholds.min_sample_days} 天为 inconclusive。
          {data.min_events_per_day
            ? `一天至少 ${data.min_events_per_day} 条事件才算样本天——单条事件的因子恒等于 ±1.0。`
            : ""}
        </div>
        <button type="button" className="btn ghost sm" onClick={onReevaluate} disabled={evalQuery.isFetching}>
          重新评估（较慢，独立于列表刷新）
        </button>
      </div>
    </section>
  );
}

export function News() {
  const queryClient = useQueryClient();
  const freshness = useFreshness();
  const [category, setCategory] = useState("全部");
  const [keyword, setKeyword] = useState("");
  const [debouncedKeyword, setDebouncedKeyword] = useState("");
  const [detail, setDetail] = useState<NewsItem | null>(null);
  // 019：列表项不含 entities，详情必须走 /api/news/events/{id} 才能拿到实体。
  const detailQuery = useQuery({
    queryKey: ["news", "detail", detail?.id],
    queryFn: () => api.newsDetail(detail?.id ?? 0),
    enabled: detail != null,
    staleTime: 5 * 60_000,
  });

  // 搜索走后端全库匹配（title / keywords），不是只在已加载的前几页里过滤
  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedKeyword(keyword.trim()), 300);
    return () => window.clearTimeout(timer);
  }, [keyword]);

  const factorQuery = useQuery({ queryKey: ["news", "factor", 30], queryFn: () => api.factor(30), staleTime: 5 * 60_000 });
  const evalQuery = useQuery({ queryKey: ["news", "eval"], queryFn: api.factorEval, staleTime: 60 * 60_000 });
  const eventsQuery = useInfiniteQuery({
    queryKey: ["news", "events", category, debouncedKeyword],
    queryFn: ({ pageParam }) =>
      api.newsEvents({
        limit: NEWS_PAGE_SIZE,
        cursor: pageParam || undefined,
        category: category === "全部" ? undefined : category,
        q: debouncedKeyword || undefined,
      }),
    initialPageParam: "",
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
    staleTime: 5 * 60_000,
  });
  const accountsQuery = useQuery({
    queryKey: ["sim", "accounts"],
    queryFn: () => api.simAccounts(),
    staleTime: 30_000,
  });

  const gate: Gate | null = accountsQuery.data?.gate ?? null;
  const series = factorQuery.data;
  const events = useMemo(
    () => eventsQuery.data?.pages.flatMap((page) => page.items) ?? [],
    [eventsQuery.data],
  );
  const total = eventsQuery.data?.pages[0]?.total ?? null;
  const latestNewsDate = eventsQuery.data?.pages[0]?.latest_news_date ?? null;

  const refresh = useCallback(() => {
    void freshness.refetch();
    void queryClient.invalidateQueries({ queryKey: ["news"] });
    void queryClient.invalidateQueries({ queryKey: ["sim", "accounts"] });
  }, [freshness, queryClient]);

  // 「更新消息面」按钮：只抓新闻，不动行情（行情走横幅上的「立即刷新数据」）
  const newsJob = useNewsJob();
  const toast = useToast();
  const [starting, setStarting] = useState(false);
  const job = newsJob.status;
  const jobRunning = Boolean(job?.running);
  const wasRunning = useRef(false);

  useEffect(() => {
    if (wasRunning.current && !jobRunning && job) {
      toast.push({ tone: job.error ? "error" : "success", message: job.message || "消息面抓取已结束" });
      refresh();
    }
    wasRunning.current = jobRunning;
  }, [jobRunning, job, toast, refresh]);

  const startNewsFetch = async () => {
    setStarting(true);
    try {
      const result = await newsJob.start();
      if (!result.ok) toast.push({ tone: "error", message: result.message });
    } finally {
      setStarting(false);
    }
  };

  const statusInfo = series ? FACTOR_STATUS_TEXT[series.status] : null;
  const today = series?.today ?? null;
  const meta = series?.meta ?? null;
  const threshold = meta?.threshold_days ?? 30;
  const weak = series ? series.meta.sample_days < threshold : false;
  const emptyText = debouncedKeyword
    ? { title: `没有匹配「${debouncedKeyword}」的事件`, desc: "试试更短的关键词或切回「全部」分类。" }
    : streamEmptyText(series?.status, meta);

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">消息面</h1>
          <p className="page-desc">浏览事件流，查看样本覆盖、因子趋势与策略准入结果。</p>
        </div>
        <div className="page-actions">
          <Link className="btn ghost" to="/settings#research">
            研究台账
          </Link>
          <button type="button" className="btn secondary" onClick={refresh} disabled={factorQuery.isFetching}>
            {factorQuery.isFetching ? <span className="spinner" aria-hidden="true" /> : null}
            重新读取
          </button>
          <button
            type="button"
            className="btn primary"
            onClick={() => void startNewsFetch()}
            disabled={starting || jobRunning}
            title="只抓当日新闻入库（等价于 afc news fetch），不动行情；抓取完成会自动刷新本页"
          >
            {starting || jobRunning ? <span className="spinner" aria-hidden="true" /> : null}
            {jobRunning ? "抓取中…" : "更新消息面"}
          </button>
        </div>
      </div>

      {jobRunning && job?.message ? (
        <div className="banner info" role="status" aria-live="polite">
          <span className="banner-text">{job.message}</span>
        </div>
      ) : null}

      <FreshnessBanner freshness={freshness.data} onRefresh={refresh} refreshing={factorQuery.isFetching} />

      <div className="kpi-row">
        <KpiCard
          label="今日事件因子 · 市场级"
          value={
            // 设计规范 14.9：样本不足时不能显示 0.00，也不能按「中性」着色。
            today && !weak ? (
              <span
                style={{
                  color:
                    Math.abs(today.factor) < 0.05
                      ? "var(--text-primary)"
                      : today.factor > 0
                        ? "var(--evt-pos-600)"
                        : "var(--evt-neg-600)",
                }}
              >
                {today.factor > 0 ? "+" : ""}
                {today.factor.toFixed(2)}
              </span>
            ) : (
              <span style={{ color: "var(--text-disabled)" }}>—</span>
            )
          }
          sub={
            weak
              ? `样本不足（${meta?.sample_days ?? "—"}/${threshold} 天有事件），不显示因子值；n_events=0 不等于中性`
              : today
                ? `${today.n_events} 条事件 · ${fmtDate(today.trade_date)}`
                : (statusInfo?.desc ?? "尚未计算")
          }
          subTone={weak ? "warn" : "neutral"}
        />
        <KpiCard
          label="今日消息面 · 已入库"
          value={meta ? `${meta.news_count} 条` : "—"}
          sub={
            meta
              ? `已抽取 ${meta.event_count} 条事件 · 最新一条 ${fmtDateTime(meta.latest_published_at)}`
              : "读取中…"
          }
          subTone={meta && meta.news_count === 0 ? "warn" : "neutral"}
        />
        <KpiCard
          label="因子样本 · 有事件的天数"
          value={meta ? `${meta.sample_days} / ${threshold} 天` : "—"}
          sub={
            weak
              ? `样本不足（当前提示词 ${meta?.prompt_version ?? "—"}，只算当天 ≥ ${meta?.min_events_per_day ?? 2} 条事件的天）`
              : "样本已满，可进入评估"
          }
          subTone={weak ? "warn" : "neutral"}
        />
        <KpiCard
          label="D 账户 · 事件驱动"
          value={
            <span
              style={{
                color:
                  gate?.state === "running"
                    ? "var(--success-text)"
                    : gate?.state === "unconfigured"
                      ? "var(--text-secondary)"
                      : "var(--warning-text)",
              }}
            >
              {gate?.state === "running"
                ? "运行中"
                : gate?.state === "stopped"
                  ? "已停用"
                  : gate?.state === "unconfigured"
                    ? "未配置"
                    : "未开启"}
            </span>
          }
          sub={gate?.state === "running" ? "与 A / B / C 同口径记账" : "闸门未过线 · 不装配（A/B/C 不受影响）"}
        />
      </div>

      <div className="grid-main">
        <div className="col">
          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">事件因子 · 近 30 个交易日</h2>
                <div className="card-sub">零轴居中：正 = 偏多，负 = 偏空；与行情红绿无关</div>
              </div>
              <Link className="btn ghost sm" to="/score">
                温度详情
              </Link>
            </div>
            <div className="card-body">
              {factorQuery.isLoading ? (
                <div className="skeleton" style={{ height: 240 }} />
              ) : factorQuery.isError ? (
                <ErrorState
                  message={(factorQuery.error as Error).message}
                  onRetry={() => void factorQuery.refetch()}
                />
              ) : series ? (
                <FactorSeriesChart series={series} />
              ) : null}
            </div>
          </section>

          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">
                  消息流
                  {eventsQuery.data
                    ? ` · 已加载 ${events.length}${total != null ? ` / 共 ${total}` : ""} 条`
                    : ""}
                </h2>
                <div className="card-sub">
                  最新一天 {latestNewsDate ?? "—"}；重要度是关键词打分，不是模型置信度；
                  方向是对 A 股整体的观点，不是涨跌
                </div>
              </div>
            </div>
            <div className="card-body">
              <div className="toolbar" style={{ marginBottom: 10 }}>
                <div className="tabs" role="tablist" aria-label="事件分类">
                  {CATEGORIES.map((item) => (
                    <button
                      key={item}
                      type="button"
                      role="tab"
                      aria-selected={category === item}
                      onClick={() => setCategory(item)}
                    >
                      {item}
                    </button>
                  ))}
                </div>
                <div className="grow" />
                <input
                  className="input"
                  style={{ width: 200 }}
                  placeholder="搜索标题 / 关键词"
                  value={keyword}
                  onChange={(event) => setKeyword(event.target.value)}
                  aria-label="搜索事件"
                />
              </div>

              {eventsQuery.isLoading ? (
                <div className="stack">
                  {[0, 1, 2, 3, 4].map((index) => (
                    <div key={index} className="skeleton" style={{ height: 60 }} />
                  ))}
                </div>
              ) : eventsQuery.isError ? (
                <ErrorState
                  message={(eventsQuery.error as Error).message}
                  onRetry={() => void eventsQuery.refetch()}
                />
              ) : (
                <>
                  <EventList
                    items={events}
                    onSelect={setDetail}
                    emptyTitle={emptyText.title}
                    emptyDesc={emptyText.desc}
                  />
                  {eventsQuery.hasNextPage ? (
                    <div style={{ marginTop: 12, textAlign: "center" }}>
                      <button
                        type="button"
                        className="btn secondary"
                        onClick={() => void eventsQuery.fetchNextPage()}
                        disabled={eventsQuery.isFetchingNextPage}
                      >
                        {eventsQuery.isFetchingNextPage ? <span className="spinner" aria-hidden="true" /> : null}
                        {eventsQuery.isFetchingNextPage ? "加载中…" : "加载更早的消息"}
                      </button>
                    </div>
                  ) : events.length > 0 ? (
                    <div className="hint-line" style={{ marginTop: 12, textAlign: "center" }}>
                      已加载全部 {events.length} 条
                    </div>
                  ) : null}
                </>
              )}
            </div>
          </section>
        </div>

        <div className="col">
          {gate ? (
            <GateCard gate={gate} />
          ) : (
            <section className="card">
              <div className="card-body">
                {accountsQuery.isError ? (
                  <ErrorState
                    message={(accountsQuery.error as Error).message}
                    onRetry={() => void accountsQuery.refetch()}
                  />
                ) : (
                  <div className="skeleton" style={{ height: 180 }} />
                )}
              </div>
            </section>
          )}

          <EvalCard evalQuery={evalQuery} onReevaluate={() => void evalQuery.refetch()} />

          {series && (
            <section className="card">
              <div className="card-head">
                <h2 className="card-title">因子卡 · 一览</h2>
              </div>
              <div className="card-body">
                <EventFactorCard series={series} compact />
              </div>
            </section>
          )}
        </div>
      </div>

      <Modal
        open={detail != null}
        title={detail?.title ?? ""}
        onClose={() => setDetail(null)}
        footer={
          detail?.url ? (
            <a className="btn secondary" href={detail.url} target="_blank" rel="noreferrer noopener">
              打开原文
            </a>
          ) : null
        }
      >
        {detail && (
          <div className="stack" style={{ gap: 10 }}>
            <div className="row-between">
              <span className="text-3" style={{ fontSize: 12 }}>
                {detail.news_date} · {detail.source} · {detail.category}
              </span>
              <span className="text-3" style={{ fontSize: 12 }}>重要度 {detail.importance}</span>
            </div>
            {detail.event ? (
              <div className="mini-stats">
                <div className="mini-stat">
                  <div className="k">事件类型</div>
                  <div className="v" style={{ fontSize: 13 }}>{detail.event.event_type}</div>
                </div>
                <div className="mini-stat">
                  <div className="k">方向（对 A 股整体）</div>
                  <div className="v" style={{ fontSize: 13 }}>
                    {detail.event.direction === 1 ? "＋ 偏多" : detail.event.direction === -1 ? "− 偏空" : "· 中性"}
                  </div>
                </div>
                <div className="mini-stat">
                  <div className="k">确定性 / 强度</div>
                  <div className="v" style={{ fontSize: 13 }}>
                    {detail.event.certainty} · {detail.event.magnitude}/3
                  </div>
                </div>
              </div>
            ) : (
              <EmptyState
                title="这条新闻尚未抽取事件"
                desc="已入库但未跑事件抽取（afc llm news-extract）。未抽取不等于中性。"
              />
            )}
            {detail.event?.evidence_span && (
              <div>
                <div className="text-3" style={{ fontSize: 12, marginBottom: 4 }}>原文摘抄（判断依据）</div>
                <p style={{ fontSize: 13, lineHeight: "20px", margin: 0 }}>{detail.event.evidence_span}</p>
              </div>
            )}
            {detail.summary && (
              <div>
                <div className="text-3" style={{ fontSize: 12, marginBottom: 4 }}>摘要</div>
                <p style={{ fontSize: 13, lineHeight: "20px", margin: 0 }}>{detail.summary}</p>
              </div>
            )}
            <div>
              <div className="text-3" style={{ fontSize: 12, marginBottom: 4 }}>
                事件实体（详情接口返回）
              </div>
              {detailQuery.isLoading ? (
                <div className="skeleton" style={{ height: 34 }} />
              ) : detailQuery.isError ? (
                <InlineError
                  error={detailQuery.error}
                  label="事件实体"
                  onRetry={() => void detailQuery.refetch()}
                />
              ) : (
                <EntityList items={(detailQuery.data?.entities ?? []) as unknown[]} />
              )}
            </div>
            <div className="hint-line">
              方向是「对未来的观点」，与已实现涨跌是两条轴；标注为传闻的事件不应单独作为决策依据。
            </div>
          </div>
        )}
      </Modal>
    </>
  );
}
