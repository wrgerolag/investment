import type { Certainty, EventDirection, NewsItem } from "../../types/evidence";
import { CERTAINTY_LABEL } from "../../types/evidence";

const DIRECTION: Record<EventDirection, { sign: string; text: string; cls: string; dots: string }> = {
  1: { sign: "＋", text: "利多", cls: "evt-pos", dots: "dots--pos" },
  0: { sign: "·", text: "中性", cls: "evt-neu", dots: "dots--neu" },
  [-1]: { sign: "−", text: "利空", cls: "evt-neg", dots: "dots--neg" },
};

const CERTAINTY_TONE: Record<Certainty, string> = {
  confirmed: "gray",
  rumor: "amber",
  analyst: "blue",
  unknown: "dashed",
};

function Dots({ count, tone }: { count: number; tone: string }) {
  return (
    <span className={`dots ${tone}`} aria-label={`强度 ${count}/3`} title={`强度 ${count}/3`}>
      {[1, 2, 3].map((index) => (
        <i key={index} className={index <= count ? "on" : ""} />
      ))}
    </span>
  );
}

export function EventRow({ item, onSelect }: { item: NewsItem; onSelect?: (item: NewsItem) => void }) {
  const event = item.event;
  const direction = DIRECTION[(event?.direction ?? 0) as EventDirection] ?? DIRECTION[0];
  const certainty = (event?.certainty ?? "unknown") as Certainty;
  const certaintyClass = CERTAINTY_TONE[certainty] === "dashed" ? "badge dashed xs" : `badge ${CERTAINTY_TONE[certainty]} xs`;

  return (
    <li>
      <div className="evt-row">
        <span className="badge gray xs">{item.category || "未分类"}</span>

        {event ? (
          <span className={`evt-badge ${direction.cls}`}>
            <span className="sign">{direction.sign}</span>
            {direction.text}
          </span>
        ) : (
          <span className="badge dashed xs" title="该新闻尚未做事件抽取">
            未抽取
          </span>
        )}

        <div style={{ minWidth: 0 }}>
          {item.url ? (
            <a
              className="evt-row__title"
              href={item.url}
              target="_blank"
              rel="noreferrer noopener"
              title={item.title}
            >
              {item.title}
            </a>
          ) : (
            <button
              type="button"
              className="evt-row__title"
              onClick={onSelect ? () => onSelect(item) : undefined}
              title={item.title}
              style={{ background: "none", border: 0, padding: 0, textAlign: "left", cursor: onSelect ? "pointer" : "default" }}
            >
              {item.title}
            </button>
          )}
          <div className="evt-row__meta">
            {event?.event_type ? `${event.event_type} · ` : ""}
            {item.source}
            {item.keywords.slice(0, 3).map((keyword) => (
              <span className="kw" key={keyword}>
                {keyword}
              </span>
            ))}
          </div>
        </div>

        <div className="evt-row__side">
          {event ? <Dots count={event.magnitude} tone={direction.dots} /> : <span style={{ width: 21 }} />}
          <span className={certaintyClass}>{CERTAINTY_LABEL[certainty]}</span>
          <span className={`imp${item.importance >= 85 ? " imp--high" : ""}`} title="重要度：关键词打分，不是模型置信度">
            {item.importance}
          </span>
          <span className="evt-time">{item.news_date.slice(5, 16)}</span>
        </div>
      </div>
    </li>
  );
}

export function EventList({
  items,
  onSelect,
  emptyTitle = "今日暂无新增事件",
  emptyDesc,
}: {
  items: NewsItem[];
  onSelect?: (item: NewsItem) => void;
  emptyTitle?: string;
  emptyDesc?: string;
}) {
  if (items.length === 0) {
    return (
      <div className="empty" style={{ border: "1px dashed var(--border-strong)", borderRadius: "var(--r-card)" }}>
        <div className="empty-title">{emptyTitle}</div>
        {emptyDesc && <div className="empty-desc">{emptyDesc}</div>}
      </div>
    );
  }
  return (
    <ul className="evt-list" role="list">
      {items.map((item) => (
        <EventRow key={item.id} item={item} onSelect={onSelect} />
      ))}
    </ul>
  );
}
