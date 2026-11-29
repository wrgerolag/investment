"""Account risk measured on whole-share tickets under explicit execution scenarios."""

from collections import defaultdict

from app.bt.rules import etf_classification


def assess_risk(report, execution, limits, rules):
    rows = {row["code"]: row for row in execution["rows"]}
    day = report.execution_day or report.as_of
    groups = {a.code: etf_classification(rules, a.code, day) for a in report.actions}

    def scenario(mode):
        cash = report.cash
        value = defaultdict(float)
        members = defaultdict(list)
        unclassified = []
        loss = 0.0
        equity = report.equity
        for a in report.actions:
            row = rows[a.code]
            side = row["side"]
            filled = side is not None and (mode == "all" or (mode == "buys_only" and side == "buy"))
            shares = a.target_shares if filled else a.current_shares
            if filled:
                cost = row["limit_amount"]
                fee = row["estimated_fee"]
                delta = -cost - fee if side == "buy" else cost - fee
                cash += delta
                equity += delta + (shares - a.current_shares) * a.ref_price
            if not shares:
                continue
            notional = shares * a.ref_price
            index, category = groups[a.code]
            if not index or not category:
                unclassified.append({"code": a.code, "value": round(notional, 2),
                                     "index": index, "category": category})
            for dimension, key in (("symbol", a.code), ("index", index), ("category", category)):
                if key:
                    value[dimension, key] += notional
                    members[dimension, key].append(a.code)
            if mode == "gap_no_sales":
                loss += notional * limits.gap_loss_pct
        caps = {"symbol": limits.max_symbol_weight, "index": limits.max_index_weight,
                "category": limits.max_category_weight}
        exposures = [
            {"dimension": dimension, "name": name, "value": round(amount, 2),
             "weight": round(amount / equity, 8) if equity > 0 else None, "cap": caps[dimension],
             "codes": members[dimension, name], "over": amount > equity * caps[dimension] + .005}
            for (dimension, name), amount in sorted(value.items())
        ]
        gap_equity = equity - loss
        return {"cash": round(cash, 2), "loss": round(loss, 2), "equity": round(gap_equity, 2),
                "cash_floor": round(gap_equity * limits.min_cash_weight, 2),
                "cash_below_floor": cash + .005 < gap_equity * limits.min_cash_weight,
                "exposures": exposures, "unclassified": unclassified}

    scenarios = {mode: scenario(mode) for mode in ("all", "buys_only", "gap_no_sales")}
    buys = {code for code, row in rows.items() if row["side"] == "buy"}
    blocked = defaultdict(set)
    for code in buys:
        index, category = groups[code]
        if (index is None and limits.max_index_weight < 1) or (category is None and limits.max_category_weight < 1):
            blocked[code].add("风险分组待核实")
    for mode in ("all", "buys_only"):
        for exposure in scenarios[mode]["exposures"]:
            if exposure["over"]:
                for code in buys.intersection(exposure["codes"]):
                    blocked[code].add(f"{exposure['name']} 超出配置的仓位上限")
        if scenarios[mode]["cash_below_floor"]:
            for code in buys:
                blocked[code].add("买单成交后现金低于配置的下限")
    return {"limits": limits.model_dump(), "scenarios": scenarios,
            "blocked": {code: sorted(issues) for code, issues in sorted(blocked.items())}}


def live_purchase_issues(limits, rules, day, equity, cash, holdings, orders, bought, candidates):
    from app.ledger.broker_review import ACTIVE

    marked = defaultdict(float, bought)
    candidate_price = {row["code"]: row["limit"] for row in candidates}
    for row in holdings:
        marked[row["code"]] += float(row["shares"]) * max(float(row["close"] or 0), candidate_price.get(row["code"], 0))
    common = []
    for order in orders:
        if order["state"] not in ACTIVE or order["side"] != "buy" or order.get("asset_type", "etf") != "etf":
            continue
        if order.get("limit") is None:
            common.append(f"{order['code']} 在途 ETF 买单缺限价，无法核实敞口")
        else:
            marked[order["code"]] += (order["shares"] - order["filled"]) * order["limit"]
    for row in candidates:
        marked[row["code"]] += row["shares"] * row["limit"]
    if equity <= 0:
        common.append("缺少盘中风控所需的对账权益")
    if cash - sum(row.get("estimated_cost", 0) for row in candidates) + .005 < equity * limits.min_cash_weight:
        common.append("拟挂买单后可用现金低于配置的下限")
    groups = {code: etf_classification(rules, code, day) for code in marked}
    issues = {row["key"]: list(common) for row in candidates}
    for i, label, cap in ((0, "同指数", limits.max_index_weight), (1, "同风险类别", limits.max_category_weight)):
        totals = defaultdict(float)
        for code, value in marked.items():
            totals[groups[code][i]] += value
        for row in candidates:
            group = groups[row["code"]][i]
            if cap < 1 and totals[None] > .005:
                issues[row["key"]].append(f"存在无法核实{label}分类的 ETF 敞口")
            if group and totals[group] > equity * cap + .005:
                issues[row["key"]].append(f"{label} {group} 拟成交后超过仓位上限")
    for row in candidates:
        if marked[row["code"]] > equity * limits.max_symbol_weight + .005:
            issues[row["key"]].append("拟成交后单只 ETF 权重超过上限")
    return issues
