import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { api } from "../lib/api";
import type { MarketKlines } from "../types/pages";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { AsyncBlock, InlineError } from "../components/AsyncBlock";
import { Badge } from "../components/Badge";
import { Money } from "../components/Delta";
import { dirClass, fmtDate, fmtDelta, fmtNum, priceDigits } from "../lib/format";
import { linePath } from "../lib/chart";

const W = 900;
const H = 260;
const VOL_H = 56;
const PAD = { t: 12, r: 16, b: 22, l: 52 };

/** /api/market/klines 的 adjust 口径中文化；后端按标的类型固定下发，本页不可切换。 */
const ADJUST_LABEL: Record<string, string> = {
  qfq: "前复权",
  hfq: "后复权",
  none: "不复权",
  nav: "单位净值",
};
function adjustLabel(value: string | undefined): string {
  if (!value) return "未标注";
  return ADJUST_LABEL[value] ?? value;
}

function LineChart({ series }: { series: MarketKlines }) {
  const { dates, closes, candles, ma, volume, mode, type } = series;
  const digits = priceDigits(type);
  const isBar = mode !== "nav" && candles.length === dates.length;
  // 日线模式的价格范围要含影线（low/high），否则蜡烛会被裁掉上下两端；
  // 基金净值模式只有一条净值线，用 closes 即可。
  const lows = isBar
    ? candles.map((candle) => (typeof candle[2] === "number" ? candle[2] : null))
    : closes;
  const highs = isBar
    ? candles.map((candle) => (typeof candle[3] === "number" ? candle[3] : null))
    : closes;
  const points = closes.filter((value): value is number => value != null);
  if (points.length < 2) {
    return <div className="hint-line">这个标的还没有足够的历史数据（至少 2 个交易日）。</div>;
  }
  const min = Math.min(
    ...lows.filter((value): value is number => value != null),
    ...points,
  );
  const max = Math.max(
    ...highs.filter((value): value is number => value != null),
    ...points,
  );
  const span = max - min || 1;
  const innerW = W - PAD.l - PAD.r;
  const plotH = H - PAD.t - PAD.b - VOL_H;
  const slot = innerW / dates.length;

  const xOf = (index: number) => PAD.l + slot * (index + 0.5);
  const yOf = (value: number) => PAD.t + plotH - ((value - min) / span) * plotH;

  // 收盘线与均线都按原始索引画、遇 null 断开（见 lib/chart.ts 的说明）：
  // 早先收盘线用 filter 后的压缩索引，序列里有一个 null 就整条左移，
  // 与蜡烛和日期刻度对不上。
  const path = linePath(closes, xOf, yOf);
  const maPaths = Object.entries(ma).map(([key, values]) => ({ key, d: linePath(values, xOf, yOf) }));
  const maxVolume = Math.max(...volume.filter((value): value is number => value != null), 1);
  const bodyWidth = Math.max(1, Math.min(7, slot * 0.66));
  // 成交量柱的左偏移必须是**自身宽度的一半**：早先偏移写 min(3, slot/2)、
  // 宽度写 min(6, slot*0.7)，slot<6 时两者不等，整排柱子比蜡烛轴左偏 slot*0.15。
  const volWidth = Math.max(1, Math.min(6, slot * 0.7));

  // x 轴刻度强制包含首末两端（旧写法 index % step===0 漏掉最后一个交易日，
  // 曲线右端永远没有日期标签）；靠近末端的常规刻度丢弃以免重叠。
  const lastIndex = dates.length - 1;
  const tickStep = Math.max(1, Math.ceil(dates.length / 6));
  const tickSet = new Set<number>([0, lastIndex]);
  for (let i = tickStep; i < lastIndex; i += tickStep) {
    if (lastIndex - i >= tickStep / 2) tickSet.add(i);
  }
  const ticks = [...tickSet].sort((a, b) => a - b);

  return (
    <>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        role="img"
        aria-labelledby="market-chart-title market-chart-desc"
        style={{ width: "100%", height: "auto" }}
      >
        <title id="market-chart-title">
          {series.name && series.name !== series.code ? `${series.name}（${series.code}）` : series.code}
          {series.mode === "nav" ? "单位净值" : "价格"}走势
        </title>
        <desc id="market-chart-desc">
          共 {dates.length} 个交易日，最低 {fmtNum(min, digits)}、最高 {fmtNum(max, digits)}；
          {isBar ? "红涨绿跌的蜡烛图" : "收盘价折线"}，虚线为 MA20、点线为 MA60，
          底部浅色柱为成交量。逐日开 / 收 / 低 / 高 / 量见下方「查看数据表」。
        </desc>
        <line x1={PAD.l} x2={W - PAD.r} y1={PAD.t} y2={PAD.t} stroke="var(--chart-grid)" />
        <line x1={PAD.l} x2={W - PAD.r} y1={PAD.t + plotH / 2} y2={PAD.t + plotH / 2} stroke="var(--chart-grid)" />
        <line x1={PAD.l} x2={W - PAD.r} y1={PAD.t + plotH} y2={PAD.t + plotH} stroke="var(--chart-baseline)" />
        <text x={2} y={PAD.t + 10} className="chart-tick">{fmtNum(max, digits)}</text>
        <text x={2} y={PAD.t + plotH / 2 + 4} className="chart-tick">{fmtNum((max + min) / 2, digits)}</text>
        <text x={2} y={PAD.t + plotH + 4} className="chart-tick">{fmtNum(min, digits)}</text>

        {volume.map((value, index) =>
          value == null ? null : (
            <rect
              key={`v-${index}`}
              x={xOf(index) - volWidth / 2}
              y={H - PAD.b - VOL_H + (VOL_H - (value / maxVolume) * VOL_H)}
              width={volWidth}
              height={Math.max(1, (value / maxVolume) * VOL_H)}
              fill="var(--border-strong)"
              opacity={0.6}
            />
          ),
        )}

        {isBar
          ? candles.map((candle, index) => {
              const open = typeof candle[0] === "number" ? candle[0] : null;
              const close = typeof candle[1] === "number" ? candle[1] : null;
              const low = typeof candle[2] === "number" ? candle[2] : null;
              const high = typeof candle[3] === "number" ? candle[3] : null;
              if (open == null || close == null || low == null || high == null) return null;
              // 红涨绿跌（A 股惯例，与全站 Delta 同一套颜色）
              const up = close >= open;
              const color = up ? "var(--up-500)" : "var(--down-500)";
              const bodyTop = yOf(Math.max(open, close));
              const bodyHeight = Math.max(1, Math.abs(yOf(open) - yOf(close)));
              return (
                <g key={`k-${index}`}>
                  <line x1={xOf(index)} x2={xOf(index)} y1={yOf(high)} y2={yOf(low)} stroke={color} strokeWidth={1} />
                  <rect
                    x={xOf(index) - bodyWidth / 2}
                    y={bodyTop}
                    width={bodyWidth}
                    height={bodyHeight}
                    fill={color}
                  />
                </g>
              );
            })
          : <path d={path} fill="none" stroke="var(--brand-600)" strokeWidth={1.6} />}

        {maPaths.map((item, index) => (
          <path
            key={item.key}
            d={item.d}
            fill="none"
            stroke={index === 0 ? "var(--cat-4)" : "var(--cat-3)"}
            strokeWidth={1.2}
            strokeDasharray={index === 0 ? "4 3" : "2 2"}
          />
        ))}

        {ticks.map((index) => (
          <text
            key={dates[index]}
            x={xOf(index)}
            y={H - 6}
            className="chart-tick"
            textAnchor={index === 0 ? "start" : index === lastIndex ? "end" : "middle"}
          >
            {dates[index].slice(5)}
          </text>
        ))}
      </svg>
      <div className="hint-line" style={{ marginTop: 4 }}>
        {isBar ? "红涨绿跌（A 股惯例）" : "收盘价折线"}；虚线 MA20、点线 MA60；底部浅色柱为成交量。
      </div>
    </>
  );
}

/**
 * 折线只画 closes；后端已返回 candles（[open, close, low, high]）与 volume，
 * 这里以数据表给出文字等价物（读屏 / 核对用）。净值模式无成交量，显示「—」。
 */
function CandlesTable({ series }: { series: MarketKlines }) {
  const { dates, candles, volume, mode } = series;
  const digits = priceDigits(series.type);
  const indices = dates.map((_, index) => index).slice(-10).reverse();
  return (
    <details className="chart-data" style={{ marginTop: 8 }}>
      <summary>查看数据表（最近 {indices.length} 个交易日 · 开 / 收 / 低 / 高 / 量）</summary>
      <div className="table-wrap" style={{ marginTop: 8 }}>
        <table className="data-table">
          <caption className="sr-only">{series.name} 最近交易日的开 / 收 / 低 / 高 / 成交量</caption>
          <thead>
            <tr>
              <th scope="col">日期</th>
              <th scope="col" className="num">开</th>
              <th scope="col" className="num">收</th>
              <th scope="col" className="num">低</th>
              <th scope="col" className="num">高</th>
              <th scope="col" className="num">成交量（股/份）</th>
            </tr>
          </thead>
          <tbody>
            {indices.map((index) => {
              const candle = candles[index] ?? [];
              const open = typeof candle[0] === "number" ? candle[0] : null;
              const close = typeof candle[1] === "number" ? candle[1] : null;
              const low = typeof candle[2] === "number" ? candle[2] : null;
              const high = typeof candle[3] === "number" ? candle[3] : null;
              const vol = typeof volume[index] === "number" ? volume[index] : null;
              return (
                <tr key={dates[index]}>
                  <td className="mono">{fmtDate(dates[index])}</td>
                  <td className="num"><Money value={open} digits={digits} /></td>
                  <td className="num"><Money value={close} digits={digits} /></td>
                  <td className="num"><Money value={low} digits={digits} /></td>
                  <td className="num"><Money value={high} digits={digits} /></td>
                  <td className="num"><span className="tnum">{vol != null ? fmtNum(vol, 0) : "—"}</span></td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {mode === "nav" && (
        <div className="hint-line" style={{ marginTop: 6 }}>
          净值模式下开 / 收 / 低 / 高均为当日单位净值，且无成交量（显示「—」）。
        </div>
      )}
    </details>
  );
}

export function Market() {
  const freshness = useFreshness();
  const [searchParams] = useSearchParams();
  const instruments = useQuery({ queryKey: ["market", "instruments"], queryFn: api.marketInstruments, staleTime: 24 * 3600_000 });
  const options = instruments.data?.options ?? [];
  const [code, setCode] = useState(searchParams.get("code") ?? "");
  const [filter, setFilter] = useState("");
  const selected = code || instruments.data?.default_code || "";

  // 从「选股 / 选基 → 看行情」带过来的 ?code= 自动选中标的
  useEffect(() => {
    const target = searchParams.get("code");
    if (target) setCode(target);
  }, [searchParams]);

  const klines = useQuery({
    queryKey: ["market", "klines", selected],
    queryFn: () => api.klines(selected, 250),
    enabled: Boolean(selected),
    staleTime: 5 * 60_000,
  });

  const series = klines.data;
  // 池外 ?code=（选股/计划/个股页跳转）不在下拉选项里，浏览器会显示第一项而与图不符
  const selectOptions = useMemo(() => {
    if (!selected || options.some((option) => option.code === selected)) return options;
    return [{ code: selected, type: series?.type ?? "", name: series?.name ?? "" }, ...options];
  }, [options, selected, series?.type, series?.name]);
  const search = filter.trim().toLocaleLowerCase();
  const visibleOptions = selectOptions.filter((option) =>
    `${option.code} ${option.name}`.toLocaleLowerCase().includes(search));
  const mobileOptions = search
    ? selectOptions.filter((option) => option.code === selected || visibleOptions.includes(option))
    : selectOptions;
  // 报价精度按资产类型：股票 2 / ETF 3 / 场外基金 4（与后端 M-2 同一口径）
  const digits = priceDigits(series?.type);
  const stats = useMemo(() => {
    if (!series || series.closes.length < 2) return null;
    const values = series.closes.filter((value): value is number => value != null);
    const last = values[values.length - 1];
    const first = values[0];
    const change = last - first;
    return {
      last,
      changePct: first ? (change / first) * 100 : 0,
      min: Math.min(...values),
      max: Math.max(...values),
      days: values.length,
    };
  }, [series]);

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">行情</h1>
        </div>
        <div className="page-actions">
          <button type="button" className="btn secondary" onClick={() => void klines.refetch()} disabled={klines.isFetching}>
            重新读取
          </button>
        </div>
      </div>

      <FreshnessBanner freshness={freshness.data} onRefresh={() => void klines.refetch()} refreshing={klines.isFetching} />

      {instruments.isError && (
        <div style={{ marginTop: 8 }}>
          <InlineError error={instruments.error} label="自选池标的" onRetry={() => void instruments.refetch()} />
        </div>
      )}

      <div className="market-workspace">
        <aside className="card market-watch" aria-label="自选行情">
          <div className="card-head">
            <h2 className="card-title">自选行情</h2>
            <span className="card-sub">{selectOptions.length} 只</span>
          </div>
          <div className="market-watch-search">
            <input className="input" type="search" value={filter} onChange={(event) => setFilter(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && search && visibleOptions.length === 1) {
                  setCode(visibleOptions[0].code);
                  setFilter("");
                }
              }}
              aria-label="筛选标的" placeholder="输入代码或名称" />
            <select className="select" value={selected} onChange={(event) => {
              setCode(event.target.value);
              setFilter("");
            }} aria-label="选择标的">
              {selectOptions.length === 0 && <option value="">暂无自选标的</option>}
              {mobileOptions.map((option) => (
                <option key={`${option.type}-${option.code}`} value={option.code}>
                  {option.code} {option.name !== option.code ? option.name : ""}
                </option>
              ))}
            </select>
            {search && !visibleOptions.length && <span className="market-mobile-empty">没有匹配的标的</span>}
          </div>
          <div className="market-watch-list">
            {visibleOptions.map((option) => (
              <button className="market-watch-item" type="button" aria-pressed={selected === option.code}
                key={`${option.type}-${option.code}`} onClick={() => setCode(option.code)}>
                <strong>{option.name || option.code}</strong>
                <span>{option.name && option.name !== option.code ? option.code : option.type}</span>
              </button>
            ))}
            {!visibleOptions.length && <div className="market-watch-empty">
              {instruments.isLoading ? "正在加载…" : search ? "没有匹配的标的" : "暂无自选标的"}
            </div>}
          </div>
        </aside>

      <section className="card">
        <div className="card-head">
          <div>
            <h2 className="card-title">
              {series
                ? series.name && series.name !== series.code
                  ? `${series.name} · ${series.code}`
                  : series.code
                : "走势"}
              {series && (
                <span className="text-3" style={{ fontSize: 12, marginLeft: 8 }}>
                  {series.mode === "nav" ? `净值序列（${adjustLabel(series.adjust)}）` : `K 线（${adjustLabel(series.adjust)}）`}
                </span>
              )}
            </h2>
            <div className="card-sub">
              {series?.mode === "nav" ? "T-1 收盘净值 · 虚线 MA20 · 点线 MA60" : "柱形为成交量 · 虚线 MA20 · 点线 MA60"}
            </div>
          </div>
          {series && <Badge tone="outline">{series.type}</Badge>}
        </div>
        <div className="card-body">
          <AsyncBlock
            isLoading={klines.isLoading}
            isError={klines.isError}
            error={klines.error}
            isEmpty={!series || series.dates.length === 0}
            empty="这个标的在库里没有行情数据。先在设置页把它加入自选池，再运行 afc sync 同步。"
            skeletonHeight={280}
            onRetry={() => void klines.refetch()}
          >
            {series && (
              <>
                <div className="mini-stats" style={{ marginBottom: 10 }}>
                  <div className="mini-stat">
                    <div className="k">最新</div>
                    <div className="v tnum">{stats ? fmtNum(stats.last, digits) : "—"}</div>
                  </div>
                  <div className="mini-stat">
                    <div className="k">区间涨跌</div>
                    <div className={`v tnum ${stats ? dirClass(stats.changePct) : ""}`}>{stats ? fmtDelta(stats.changePct) : "—"}</div>
                  </div>
                  <div className="mini-stat">
                    <div className="k">区间低 / 高</div>
                    <div className="v tnum" style={{ fontSize: 13 }}>{stats ? `${fmtNum(stats.min, digits)} / ${fmtNum(stats.max, digits)}` : "—"}</div>
                  </div>
                  <div className="mini-stat">
                    <div className="k">样本</div>
                    <div className="v tnum">{stats ? `${stats.days} 天` : "—"}</div>
                  </div>
                </div>
                <LineChart series={series} />
                <CandlesTable series={series} />
              </>
            )}
          </AsyncBlock>
        </div>
      </section>
      </div>

      <div className="hint-line" style={{ marginTop: 10 }}>
        指数使用不复权日线，股票和 ETF 使用前复权日线。价格截至最近已同步的收盘。
      </div>
    </>
  );
}
