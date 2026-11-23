import json
import subprocess

BASE = "http://127.0.0.1:8848"


def fetch(path):
    out = subprocess.run(
        ["curl", "--noproxy", "*", "-s", BASE + path],
        capture_output=True, text=True,
    )
    try:
        return json.loads(out.stdout)
    except Exception:
        return {"__RAW__": out.stdout[:200]}


def shape(v, depth=0, _seen=None):
    _seen = _seen or set()
    if v is None:
        return "null"
    t = type(v).__name__
    if t in ("int", "float", "str", "bool"):
        if t == "str" and len(v) > 40:
            return f"str[{len(v)}]"
        return t
    if t == "list":
        if not v:
            return "list[]"
        return "list[" + shape(v[0], depth, _seen) + "]"
    if t == "dict":
        if depth >= 2 or id(v) in _seen:
            return "dict{...}"
        _seen = _seen | {id(v)}
        inner = {}
        for k, val in v.items():
            inner[k] = shape(val, depth + 1, _seen)
        return "dict{" + ", ".join(f"{k}:{tv}" for k, tv in inner.items()) + "}"
    return t


def payload(body):
    if isinstance(body, dict) and "data" in body and "meta" in body:
        return body["data"], "ENVELOPE"
    return body, "BARE"


ENDPOINTS = [
    "/api/freshness",
    "/api/sync/status",
    "/api/universe/refresh/status",
    "/api/news/refresh/status",
    "/api/trades?limit=3",
    "/api/plans?days=400",
    "/api/market/instruments",
    "/api/market/klines?code=510300&days=30",
    "/api/signals?days=10",
    "/api/score/detail",
    "/api/funds",
    "/api/stocks",
    "/api/backtest?code=510300",
    "/api/pick",
    "/api/portfolio-advice",
    "/api/tracking",
    "/api/sim/accounts",
    "/api/sim/journal?account=A-trend-guard&days=120",
    "/api/sim/position?code=510300&account=A-trend-guard",
    "/api/sim/audit?days=30",
    "/api/news/events?limit=2",
    "/api/news/factor?days=10",
    "/api/news/factor/eval",
    "/api/research/trials?limit=2",
    "/api/funds/profiles?codes=110022,000300",
    "/api/action-plans",
    "/api/reports?limit=5",
    "/api/settings",
    "/api/positions",
    "/api/score?days=20",
    "/api/calendar/today",
    "/api/plans/generate/status",
]

for ep in ENDPOINTS:
    try:
        body = fetch(ep)
        data, kind = payload(body)
        print(f"\n### {ep}  [{kind}]")
        print("  " + shape(data, 0))
    except Exception as e:
        print(f"\n### {ep}  ERROR {e}")
