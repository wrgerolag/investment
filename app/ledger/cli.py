"""`afc ledger` 子命令：真实账本。

设计原则：所有命令**只读写本地库**，不发网络请求、不下单。
导入是「预览 → 确认」两步，任何不合格行默认整批拒绝。
"""

from __future__ import annotations

import csv
from datetime import date
from pathlib import Path
from typing import Annotated, Any

import typer

from app.config import load_settings
from app.db import get_engine, run_migrations
from app.ledger import service, store
from app.ledger.csvio import write_template

ledger_app = typer.Typer(help="真实账本：交割单导入、日终对账、真实收益与归因（本机记账，不接券商）")


def _engine() -> Any:
    settings = load_settings()
    engine = get_engine(settings)
    run_migrations(engine, settings=settings)
    return engine


def _parse_day(raw: str) -> date:
    return date.fromisoformat(raw)


def _fmt_money(value: float | None) -> str:
    return "—" if value is None else f"{value:,.2f}"


def _fmt_pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:+.2f}%"


@ledger_app.command("init")
def ledger_init(
    alias: Annotated[str, typer.Option("--alias", help="账户别名，如 main")],
    start: Annotated[str, typer.Option("--start", help="启用日 YYYY-MM-DD（期初状态的日期）")],
    cash: Annotated[float, typer.Option("--cash", help="期初现金（元）")] = 0.0,
    broker: Annotated[str | None, typer.Option("--broker", help="券商标识")] = None,
    fingerprint: Annotated[str | None, typer.Option("--fingerprint", help="资金账号 sha256 前 12 位（可选）")] = None,
    note: Annotated[str | None, typer.Option("--note")] = None,
) -> None:
    """建立账户主档（期初现金 + 启用日）。已有则覆盖期初设置。"""
    engine = _engine()
    store.create_account(
        engine,
        alias=alias,
        start_date=_parse_day(start),
        initial_cash=cash,
        broker=broker,
        acct_fingerprint=fingerprint,
        note=note,
    )
    account = store.get_account(engine, alias)
    typer.secho(f"账户 {alias} 已就绪", fg=typer.colors.GREEN)
    typer.echo(f"  启用日 {account['start_date']}  期初现金 {_fmt_money(float(account['initial_cash']))}")


@ledger_app.command("template")
def ledger_template(
    out: Annotated[Path, typer.Option("--out", help="模板输出路径")] = Path("data/ledger/template.csv"),
) -> None:
    """写出交割单 CSV 模板（带示例行）。"""
    path = write_template(out)
    typer.secho(f"模板已写入 {path}", fg=typer.colors.GREEN)
    typer.echo("列：event_id,date,kind,code,asset_type,shares,price,fee,amount,plan_id")


@ledger_app.command("preview")
def ledger_preview(
    alias: Annotated[str, typer.Option("--alias")],
    file: Annotated[Path, typer.Option("--file", "-f", help="交割单 CSV")],
) -> None:
    """导入预演：显示将发生的变化，不写库。"""
    engine = _engine()
    try:
        result = service.preview_import(engine, alias, file)
    except service.LedgerServiceError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=2) from exc

    typer.echo(f"文件 {result['file']}")
    typer.echo(f"  有效 {result['valid']} 行，新增 {result['new']}，重复 {result['duplicate']}")
    if result["issues"]:
        typer.secho(f"  不合格 {len(result['issues'])} 行：", fg=typer.colors.RED)
        for msg in result["issues"][:10]:
            typer.echo(f"    {msg}")
    typer.echo(f"  现金  {_fmt_money(result['cash_before'])} → {_fmt_money(result['cash_after'])}")
    before, after = result["positions_before"], result["positions_after"]
    keys = sorted(set(before) | set(after))
    for key in keys:
        b, a = before.get(key, 0.0), after.get(key, 0.0)
        if abs(a - b) > 1e-6:
            typer.echo(f"  持仓  {key}  {b:g} → {a:g}")


@ledger_app.command("import")
def ledger_import(
    alias: Annotated[str, typer.Option("--alias")],
    file: Annotated[Path, typer.Option("--file", "-f", help="交割单 CSV")],
    allow_partial: Annotated[
        bool, typer.Option("--allow-partial", help="有不合格行时也导入合格行（默认整批拒绝）")
    ] = False,
) -> None:
    """导入交割单（幂等：同一 event_id 不会重复入账）。"""
    engine = _engine()
    try:
        result = service.import_csv(engine, alias, file, allow_partial=allow_partial)
    except service.LedgerServiceError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=2) from exc

    if not result["committed"]:
        typer.secho(f"未导入：{result['reason']}", fg=typer.colors.RED)
        for msg in result["issues"][:10]:
            typer.echo(f"  {msg}")
        raise typer.Exit(code=1)

    typer.secho(f"已导入 {result['inserted']} 条（重复跳过 {result['duplicate']} 条）", fg=typer.colors.GREEN)
    typer.echo(f"  现金 {_fmt_money(result['cash_before'])} → {_fmt_money(result['cash_after'])}")


@ledger_app.command("reverse")
def ledger_reverse(
    alias: Annotated[str, typer.Option("--alias")],
    event_id: Annotated[str, typer.Option("--event", help="要冲销的 event_id")],
) -> None:
    """冲销一条尚未日终锁定的流水（锁定后的日期只能补更正事件）。"""
    engine = _engine()
    try:
        result = service.reverse_event(engine, alias, event_id)
    except service.LedgerServiceError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=2) from exc
    typer.secho(f"已冲销 {result['event_id']}（删除 {result['removed']} 条）", fg=typer.colors.GREEN)


@ledger_app.command("rebuild")
def ledger_rebuild(
    alias: Annotated[str, typer.Option("--alias")],
    start: Annotated[str | None, typer.Option("--start", help="起始日，默认账户启用日")] = None,
    end: Annotated[str | None, typer.Option("--end", help="结束日，默认今天")] = None,
) -> None:
    """重放流水并逐日估值，写快照（缺价的日子标 incomplete）。"""
    engine = _engine()
    account = store.get_account(engine, alias)
    if account is None:
        typer.secho(f"账户 {alias} 不存在", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    begin = _parse_day(start) if start else account["start_date"]
    finish = _parse_day(end) if end else date.today()
    rows = service.rebuild_snapshots(engine, alias, begin, finish)
    if not rows:
        typer.secho("区间内没有交易日（检查交易日历是否已补齐）", fg=typer.colors.YELLOW)
        return
    incomplete = [r for r in rows if r["status"] != "complete"]
    typer.secho(f"已写 {len(rows)} 个快照：{rows[0]['trade_date']} ~ {rows[-1]['trade_date']}", fg=typer.colors.GREEN)
    if incomplete:
        typer.secho(f"  其中 {len(incomplete)} 天缺价（不计入净值）", fg=typer.colors.YELLOW)
        for row in incomplete[:5]:
            typer.echo(f"    {row['trade_date']} 缺 {', '.join(row['missing'])}")
    last = rows[-1]
    typer.echo(
        f"  最新：现金 {_fmt_money(last['cash'])}  市值 {_fmt_money(last['market_value'])}  "
        f"权益 {_fmt_money(last['total_equity'])}"
    )


def _read_positions(path: Path) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], float]]:
    """读券商持仓 CSV：code,asset_type,shares[,sellable]。"""
    shares: dict[tuple[str, str], float] = {}
    sellable: dict[tuple[str, str], float] = {}
    text = path.read_text(encoding="utf-8-sig")
    for row in csv.DictReader(text.splitlines()):
        raw_code = (row.get("code") or "").strip()
        if not raw_code.isascii() or not raw_code.isdigit() or len(raw_code) > 6:
            raise typer.BadParameter("持仓文件包含无效的证券代码")
        code = raw_code.zfill(6)
        asset_type = (row.get("asset_type") or "etf").strip().lower()
        key = (code, asset_type)
        if key in shares or asset_type not in {"stock", "etf"}:
            raise typer.BadParameter(f"持仓文件含重复标的或无效类型：{key}")
        shares[key] = float((row.get("shares") or "0").strip() or 0)
        if row.get("sellable"):
            sellable[key] = float(row["sellable"])
    return shares, sellable


@ledger_app.command("reconcile")
def ledger_reconcile(
    alias: Annotated[str, typer.Option("--alias")],
    day: Annotated[str, typer.Option("--date", help="对账日 YYYY-MM-DD")],
    cash: Annotated[float, typer.Option("--cash", help="券商端现金（元）")],
    positions: Annotated[Path, typer.Option("--positions", help="券商持仓 CSV：code,asset_type,shares[,sellable]")],
    available: Annotated[float | None, typer.Option("--available", help="券商可用资金（元）")] = None,
    note: Annotated[str | None, typer.Option("--note")] = None,
    preview: Annotated[bool, typer.Option("--preview")] = False,
) -> None:
    """日终对账：份额逐只一致且现金差 <0.01 元才通过；通过后锁定当日。"""
    engine = _engine()
    shares, sellable = _read_positions(positions)
    result = service.reconcile_day(
        engine, alias, _parse_day(day),
        broker_cash=cash, broker_positions=shares,
        broker_available_cash=available, sellable=sellable, note=note, confirm=not preview,
    )
    if preview:
        typer.echo(f"预检 {result['trade_date']}，现金差 {result['cash_diff']:+.2f} 元")
        for line in result["detail"]:
            typer.echo(f"  {line}")
    elif result["passed"]:
        typer.secho(f"{result['trade_date']} 对账通过（现金差 {result['cash_diff']:+.2f} 元），已锁定", fg=typer.colors.GREEN)
    else:
        typer.secho(f"{result['trade_date']} 对账未通过", fg=typer.colors.RED)
        for line in result["detail"]:
            typer.echo(f"  {line}")


@ledger_app.command("reopen")
def ledger_reopen(
    alias: Annotated[str, typer.Option("--alias")],
    day: Annotated[str, typer.Option("--date")],
    reason: Annotated[str, typer.Option("--reason")],
) -> None:
    """归档原券商快照并重开本日及之后的已锁日。"""
    service.reopen_day(_engine(), alias, _parse_day(day), reason)
    typer.echo("已保存原对账记录，请处理晚到流水并重新对账")


@ledger_app.command("report")
def ledger_report(
    alias: Annotated[str, typer.Option("--alias")],
    start: Annotated[str | None, typer.Option("--start")] = None,
    end: Annotated[str | None, typer.Option("--end")] = None,
    out: Annotated[Path | None, typer.Option("--out", help="导出 markdown")] = None,
) -> None:
    """区间绩效：TWR / XIRR / 基准超额 / 四桶归因。"""
    engine = _engine()
    account = store.get_account(engine, alias)
    if account is None:
        typer.secho(f"账户 {alias} 不存在", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    begin = _parse_day(start) if start else account["start_date"]
    finish = _parse_day(end) if end else date.today()
    data = service.report(engine, alias, begin, finish)
    perf, attr = data["performance"], data["attribution"]

    lines = [
        f"# 真实账本区间报告 · {alias}",
        "",
        f"- 区间：{perf.start} ~ {perf.end}（{perf.trading_days} 个收益日）",
        f"- 对账：通过 {data['reconciled_days']} 天 / 未通过 {data['mismatch_days']} 天",
        "",
        "## 绩效",
        "",
        "| 指标 | 数值 |",
        "| --- | ---: |",
        f"| TWR（时间加权） | {_fmt_pct(perf.twr)} |",
        f"| 年化（TWR） | {_fmt_pct(perf.annual)} |",
        f"| XIRR（资金加权） | {_fmt_pct(perf.xirr)} |",
        f"| 基准 510300 | {_fmt_pct(perf.benchmark)} |",
        f"| 超额 | {_fmt_pct(perf.excess)} |",
        f"| 信息比率 IR | {'—' if perf.ir is None else f'{perf.ir:.2f}'} |",
        f"| 最大回撤 | {_fmt_pct(perf.max_drawdown)} |",
        f"| 费用合计 | {perf.total_fee:,.2f} 元 |",
        "",
        "## 四桶归因（近似口径）",
        "",
        "| 桶 | 贡献 |",
        "| --- | ---: |",
        f"| 仓位（平均 {attr.avg_weight * 100:.1f}% × 基准） | {_fmt_pct(attr.exposure)} |",
        f"| 择时（仓位偏离） | {_fmt_pct(attr.timing)} |",
        f"| 选股（仓位加权超额） | {_fmt_pct(attr.selection)} |",
        f"| 行为（交易成本） | {_fmt_pct(attr.behavior)} |",
        f"| **合计** | **{_fmt_pct(attr.explained)}** |",
        f"| 残差（实际 − 四桶） | {_fmt_pct(attr.residual)} |",
        f"| 参考：现金拖累（相对基准，不计入四桶） | {_fmt_pct(attr.cash_drag)} |",
        "",
        f"> {attr.note}；因此不能当作标准 Brinson 归因使用。"
        "现金拖累是相对量，不参与可加性校验。",
    ]
    if perf.skipped:
        lines += ["", f"> 缺价跳过 {len(perf.skipped)} 天：" + "、".join(str(d) for d in perf.skipped[:10])]

    body = "\n".join(lines)
    typer.echo(body)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(body + "\n", encoding="utf-8")
        typer.secho(f"\n已写入 {out}", fg=typer.colors.GREEN)


@ledger_app.command("status")
def ledger_status() -> None:
    """列出真实账本账户与对账进度。"""
    engine = _engine()
    rows = store.list_accounts(engine)
    if not rows:
        typer.echo("还没有真实账户。先跑 `afc ledger init --alias main --start YYYY-MM-DD --cash N`")
        return
    typer.echo(f"{'账户':<12}{'启用日':<12}{'期初现金':>12}{'流水':>8}  最近对账")
    for row in rows:
        typer.echo(
            f"{row['account_alias']:<12}{str(row['start_date']):<12}"
            f"{float(row['initial_cash']):>12,.2f}{int(row['events']):>8}  {row['last_reconciled'] or '—'}"
        )


def register(app: typer.Typer) -> None:
    app.add_typer(ledger_app, name="ledger")
