"""给含已消费 holdout 的结果文件打标（不改原始数据）。

做法
----
* 原始 JSON 一个字节都不动；
* 每个受影响的文件旁边写 ``<文件名>.status.json`` 侧车；
* 另写一份索引 ``data/artifact_status.json``，列出全部状态。

为什么用侧车而不是改文件
------------------------
这些文件是历史证据，改内容会破坏可复现性与 hash；侧车能保证"任何人打开目录
都能看到状态"，同时保留原始字节。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
REGISTRY = DATA / "artifact_status.json"
HOLDOUT_START = date(2025, 1, 1)
HOLDOUT_END = date(2026, 10, 15)

#: 需要检查的结果文件（按前缀匹配，避免把参数文件也卷进来）。
CANDIDATES = (
    "validation.json",
    "validation_next_open.json",
    "validation_tier_b.json",
    "walk_forward.json",
    "walk_forward_next_open.json",
    "tier_b_validation.json",
    "tier_b_validation_t1nav.json",
    "screen_factor_validation.json",
    "screen_factor_validation_with_delisted.json",
)

DATE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")


def _max_date(path: Path) -> date | None:
    """文件内最大的**数据日期**。

    跳过 generated_at / recorded_at / marked_at 等元数据行，否则"生成日期"
    会被误当成数据窗口，把所有文件都判成含 holdout。
    """
    found: list[date] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if any(key in line for key in ("generated_at", "recorded_at", "marked_at", "updated_at")):
            continue
        for raw in DATE_RE.findall(line):
            try:
                found.append(date.fromisoformat(raw))
            except ValueError:
                continue
    return max(found) if found else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def mark(path: Path) -> dict:
    latest = _max_date(path)
    overlap = latest is not None and latest > date(2024, 12, 31)
    status = "contains_consumed_holdout" if overlap else "clean"
    record = {
        "artifact": path.name,
        "path": str(path.relative_to(ROOT)),
        "status": status,
        "status_label": "含已消费 holdout" if overlap else "未触及 holdout",
        "holdout_window": [HOLDOUT_START.isoformat(), HOLDOUT_END.isoformat()],
        "evidence": {
            "max_date_in_file": None if latest is None else latest.isoformat(),
            "holdout_overlap": overlap,
        },
        "sha256": _sha256(path),
        "size_bytes": path.stat().st_size,
        "marked_at": datetime.now().isoformat(timespec="seconds"),
        "note": (
            "文件内容覆盖 2025-01-01 起的 holdout 区间，不能作为独立样本外证据；"
            "结论只能用于回溯性描述，晋级一律走前向纸面跟踪。"
            if overlap
            else "未发现 holdout 区间内的数据。"
        ),
        "original_modified": False,
    }
    sidecar = path.with_name(path.name + ".status.json")
    sidecar.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def main() -> int:
    records = []
    for name in CANDIDATES:
        path = DATA / name
        if path.is_file():
            records.append(mark(path))
    registry = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "rule": "文件内最大日期 > 2024-12-31 即视为含已消费 holdout",
        "holdout_window": [HOLDOUT_START.isoformat(), HOLDOUT_END.isoformat()],
        "artifacts": records,
    }
    REGISTRY.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")

    print("=" * 80)
    for record in records:
        print(f"{record['artifact']:42s} {record['status_label']}"
              f"  最大日期={record['evidence']['max_date_in_file']}")
    print(f"\n索引：{REGISTRY}")
    print("原始文件未修改；每份文件旁已生成 .status.json 侧车。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
