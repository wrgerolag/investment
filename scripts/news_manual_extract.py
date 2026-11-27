"""人工（非 LLM API）新闻事件抽取：导出批次 / 校验写回。

用途：不想调用配置里的 API key 时，由人（或对话里的模型）逐条判断，
再用与线上完全相同的闸门（`build_event` 的结构 + 引用校验）写回。

两步：
    python scripts/news_manual_extract.py export --date 2026-11-27 --size 60 --out data/news_manual/d1127_a.json
    # 人工/模型产出 output JSON 后再：
    python scripts/news_manual_extract.py apply --input data/news_manual/d1127_a.json --output data/news_manual/d1127_a_out.json

output JSON 格式（数组，按 id 对应）::

    [{"id": 1, "event_type": "货币政策", "direction": 1, "magnitude": 2,
      "certainty": "confirmed", "horizon_days": 5,
      "entities": ["央行"], "evidence_span": "央行宣布下调存款准备金率"}]

`evidence_span` 必须是标题或摘要的连续子串，否则整条丢弃（与线上同一闸门）。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from loguru import logger  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.data.news_event import (  # noqa: E402
    EventValidationError,
    build_event,
    load_extracted_keys,
    load_instrument_names,
    load_news_items,
    save_events,
)

#: 与线上同一版本号，避免同一新闻被两套版本各记一遍
PROMPT_VERSION = "v4"
MODEL = "workbuddy-manual"


def _pending(settings, day: date, size: int, offset: int) -> list[dict]:
    items = load_news_items(settings, day)
    done = load_extracted_keys(settings, day, PROMPT_VERSION)
    from app.llm.types import sha256_hex

    out = []
    for item in items:
        if (str(item["source"]), sha256_hex(str(item["title"]))) in done:
            continue
        out.append(item)
    return out[offset : offset + size]


def cmd_export(args) -> int:
    settings = load_settings()
    day = date.fromisoformat(args.date)
    items = _pending(settings, day, args.size, args.offset)
    rows = [
        {
            "id": int(it["id"]),
            "news_date": str(it["news_date"]),
            "source": str(it["source"] or ""),
            "importance": int(it["importance"] or 0),
            "title": str(it["title"] or ""),
            "summary": str(it["summary"] or "")[: args.summary_chars],
        }
        for it in items
    ]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"导出 {len(rows)} 条 -> {out}")
    return 0 if rows else 1


def cmd_apply(args) -> int:
    settings = load_settings()
    items = {int(it["id"]): it for it in json.loads(Path(args.input).read_text(encoding="utf-8"))}
    payloads = json.loads(Path(args.output).read_text(encoding="utf-8"))
    name_to_code = load_instrument_names(settings)
    events, bad = [], []
    for payload in payloads:
        item = items.get(int(payload.get("id") or 0))
        if item is None:
            bad.append((payload.get("id"), "id 不在 input 里"))
            continue
        # evidence_span 留空 = 用标题原文兜底。标题本身就是原文的子串，
        # 仍会过 `evidence_ok` 的引用校验；填了则以填的为准。
        if not str(payload.get("evidence_span") or "").strip():
            payload = {**payload, "evidence_span": str(item["title"])[:120]}
        try:
            events.append(
                build_event(
                    item,
                    payload,
                    model=MODEL,
                    prompt_version=PROMPT_VERSION,
                    name_to_code=name_to_code,
                )
            )
        except EventValidationError as exc:
            bad.append((item["id"], str(exc)))
    saved = save_events(settings, events)
    print(f"校验通过 {len(events)} 条，写入新增 {saved} 条，丢弃 {len(bad)} 条")
    for news_id, why in bad[:10]:
        print(f"  丢弃 {news_id}: {why}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    ex = sub.add_parser("export")
    ex.add_argument("--date", required=True)
    ex.add_argument("--size", type=int, default=60)
    ex.add_argument("--offset", type=int, default=0)
    ex.add_argument("--summary-chars", type=int, default=180)
    ex.add_argument("--out", required=True)
    ap = sub.add_parser("apply")
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    args = parser.parse_args()
    logger.remove()
    return cmd_export(args) if args.cmd == "export" else cmd_apply(args)


if __name__ == "__main__":
    raise SystemExit(main())
