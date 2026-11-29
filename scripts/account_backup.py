"""备份 PostgreSQL 和本地状态，在临时数据库中验证恢复。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from app.bt.paper_etf import archived_orders, replay_batch
from app.config import load_settings
from app.db import create_db_engine
from app.ledger.closing_tickets import TICKET_PATTERN, link
from app.ledger.csvio import LedgerEvent
from app.ledger.engine import book_on, replay

ROOT = Path(__file__).resolve().parents[1]
STATE = (
    "data/etf/model_state.json",
    "data/settings_overrides.json",
    "logs/ops_state.json",
    "logs/scheduler_runs.json",
    "data/paper",
    "data/reports",
)
CRITICAL = (
    "schema_version", "portfolio", "trades", "position_adjustment", "account_ledger", "account_day",
    "real_account", "real_event", "real_snapshot", "real_position_snapshot", "real_day_lock", "real_reconcile_history",
    "trade_plan", "etf_plan_batch", "plan_execution_event", "sim_account", "sim_position",
    "sim_trade", "sim_equity", "sim_decision", "sim_advice_order",
    "broker_execution_snapshot", "etf_forward_window", "etf_forward_note", "operation_attempt",
    "investment_campaign", "investment_target", "investment_ticket", "investment_cash_allocation",
    "closing_execution_ticket", "closing_quote_snapshot", "closing_historical_review",
)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fingerprint(conn, tables=CRITICAL) -> dict[str, str]:
    hashes = {}
    for name in tables:
        check = hashlib.sha256()
        # COLLATE applies to the expression. PostgreSQL only permits a bare output alias in ORDER BY.
        query = sql.SQL("COPY (SELECT row FROM (SELECT to_jsonb(t)::text AS row FROM {} AS t) q "
                        "ORDER BY row COLLATE \"C\") TO STDOUT").format(sql.Identifier(name))
        with conn.cursor().copy(query) as rows:
            for row in rows:
                check.update(row)
        hashes[name] = check.hexdigest()
    return hashes


def command(settings, bin_dir: Path | None, name: str, database: str, *args: str) -> None:
    binary = str(bin_dir / name) if bin_dir else name
    db = settings.database
    env = os.environ.copy()
    env["PGPASSWORD"] = db.password
    subprocess.run(
        [binary, "--host", db.host, "--port", str(db.port), "--username", db.user,
         "--no-password", "--dbname", database, *args],
        check=True, env=env,
    )


def tickets(conn, batch_id: int) -> list[dict]:
    row = conn.execute("SELECT report FROM etf_plan_batch WHERE id=%s AND scope='real'", (batch_id,)).fetchone()
    if row is None or not row[0].get("execution_day"):
        raise ValueError(f"批次 {batch_id} 缺少单日真实 ETF 票据")
    return archived_orders(row[0])


def _check_report_revision(report):
    payload = {k: v for k, v in report.items() if k not in {"revision", "generated_at"}}
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False).encode())
    if digest.hexdigest() != report["revision"]:
        raise ValueError("独立日报版本摘要与内容不一致")


def _executed_previous_tickets(report, events, day, previous_reports):
    refs = {link(t) for t in report["tickets"]}
    wanted = {e.plan_id for e in events if e.event_date == day and e.kind in {"buy", "sell"}
              and e.plan_id and re.fullmatch(TICKET_PATTERN, e.plan_id)} - refs
    tickets, revisions = [], {}
    for prior in sorted(previous_reports, key=lambda item: (item["generated_at"], item["revision"]), reverse=True):
        if any(prior.get(key) != report.get(key) for key in ("account", "asset_scope", "day", "execution_day")):
            continue
        matching = [ticket for ticket in prior["tickets"] if link(ticket) in wanted]
        if matching:
            _check_report_revision(prior)
            for ticket in matching:
                ref = link(ticket)
                tickets.append(ticket)
                revisions[ref] = prior["revision"]
                wanted.discard(ref)
        if not wanted:
            break
    if wanted:
        raise ValueError(f"存在缺少原始归档版本的成交票据 {'、'.join(sorted(wanted))}")
    return tickets, revisions


def scoped_receipt(conn, report: dict, previous_reports=None) -> dict:
    """Replay the current report and any earlier revision that actually led to a trade."""
    _check_report_revision(report)
    asset, alias = report["asset_scope"], report["account"]
    day, execution = date.fromisoformat(report["day"]), date.fromisoformat(report["execution_day"])
    with conn.cursor(row_factory=dict_row) as cursor:
        book = cursor.execute("SELECT asset_scope,initial_cash FROM real_account WHERE account_alias=%s", (alias,)).fetchone()
        if not book or book["asset_scope"] != asset or execution <= day:
            raise ValueError("独立日报的账本、资产或执行日期不一致")
        events = [LedgerEvent(**row) for row in cursor.execute("""
            SELECT event_id,event_date,kind,code,asset_type,COALESCE(shares,0)::float8 AS shares,
                   COALESCE(price,0)::float8 AS price,fee::float8,COALESCE(amount,0)::float8 AS amount,
                   plan_id,broker_time,broker_sequence,(to_jsonb(e)->>'opening_date')::date AS opening_date
            FROM real_event e WHERE account_alias=%s AND event_date<=%s ORDER BY event_date,id
        """, (alias, execution))]
        fills = {}
        ticket_sides = {}
        prior, previous_revisions = (_executed_previous_tickets(report, events, execution, previous_reports)
                                     if previous_reports is not None else ([], {}))
        for ticket in [*report["tickets"], *prior]:
            if ticket["asset_type"] != asset:
                raise ValueError("独立日报含另一套账本的票据")
            ticket_id = link(ticket)
            if not ticket_id:
                continue
            if ticket.get("campaign_ticket_id"):
                query = """
                SELECT t.payload,t.valid_on,c.account_alias
                FROM investment_ticket t JOIN investment_campaign c ON c.id=t.campaign_id WHERE t.id=%s
                """
            else:
                query = "SELECT payload,valid_on,account_alias FROM closing_execution_ticket WHERE id=%s"
            archived = cursor.execute(query, (ticket_id,)).fetchone()
            fields = ("asset_type", "code", "side", "role", "horizon", "operator", "trigger", "limit", "shares", "oco_group", "estimated_cost")
            if (not archived or archived["valid_on"] != execution or archived["account_alias"] != alias
                    or any(ticket.get(k) != archived["payload"].get(k) for k in fields)):
                raise ValueError(f"独立日报票据 {ticket_id} 与归档交易参数不一致")
            fills[ticket_id] = {"shares": 0, "cost": 0.0}
            ticket_sides[ticket_id] = ticket["side"]
        for event in events:
            if event.event_date == execution and ticket_sides.get(event.plan_id) == event.kind:
                fill = fills[event.plan_id]
                fill["shares"] += int(event.shares) if event.shares % 1 == 0 else event.shares
                if event.kind == "sell":
                    fill["proceeds"] = round(fill.get("proceeds", 0) + event.cash_delta, 2)
                else:
                    fill["cost"] = round(fill["cost"] - event.cash_delta, 2)
    initial = float(book["initial_cash"])
    timeline = replay(events, initial)
    closing = book_on(timeline, day, initial)
    result = book_on(timeline, execution, initial)
    return {"asset": asset, "day": str(day), "execution_day": str(execution), "revision": report["revision"],
            "tickets": len(report["tickets"]), "fills": fills, "opening_cash": round(closing.cash, 2),
            "closing_cash": round(result.cash, 2),
            "holdings": {f"{code}/{kind}": pos.shares for (code, kind), pos in result.held().items()},
            **({"previous_revisions": previous_revisions} if previous_reports is not None else {})}


def scoped_reports(settings, conn, staging, selected):
    from app.analysis.closing_report import archived_reports, scoped_settings

    results = {}
    for asset in ("etf", "stock"):
        folder = settings.closing_report.directory / asset
        paths = [folder / f"{day}.json" for day in selected] if selected else sorted(folder.glob("????-??-??.json"), reverse=True)
        for source in paths:
            if not source.is_file():
                continue
            raw = source.read_bytes()
            report = json.loads(raw)
            valid = (report.get("account") and report.get("execution_day") and report["status"] in {"actions", "none"}
                     and (report["tickets"] or selected))
            if not valid:
                continue
            target = staging / "scoped_reports" / asset / source.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            history = archived_reports(scoped_settings(settings, asset), source.stem)
            receipt = scoped_receipt(conn, report, history)
            needed = set(receipt["previous_revisions"].values())
            for revision in history:
                if revision["revision"] in needed:
                    version_file = target.with_suffix("") / f"{revision['revision']}.json"
                    version_file.parent.mkdir(parents=True, exist_ok=True)
                    version_file.write_text(json.dumps(revision, ensure_ascii=False), encoding="utf-8")
            results[str(target.relative_to(staging))] = receipt
            if not selected:
                break
    if selected and not results:
        raise ValueError("指定日期没有可重放的独立账本日报")
    return results


def backup(settings, args) -> Path:
    destination = args.archive or ROOT / "data" / "backups" / (
        f"account-{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}.tar"
    )
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise ValueError("备份文件已存在")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staging = Path(tmp)
        dump = staging / "database.dump"
        db = settings.database
        replay_inputs = {}
        with psycopg.connect(db.psycopg_dsn()) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            snapshot = conn.execute("SELECT pg_export_snapshot()").fetchone()[0]
            hashes = fingerprint(conn)
            for batch_id in args.replay_batch:
                replay_inputs[str(batch_id)] = tickets(conn, batch_id)
            scoped_inputs = scoped_reports(settings, conn, staging, getattr(args, "replay_scoped", []))
            command(settings, args.pg_bin, "pg_dump", db.database, "--format=custom",
                    "--no-owner", "--no-acl", "--snapshot", snapshot, "--file", str(dump))
        config = Path(settings.config_path) if settings.config_path else None
        if config is not None:
            shutil.copyfile(config, staging / "config.yaml")
        for label, source in (("exchange_rules.csv", settings.etf_plan.exchange_rules_path),
                              ("corporate_actions.csv", settings.etf_plan.corporate_actions_path),
                              ("stock_fundamentals.csv", settings.closing_report.stock_fundamentals_path)):
            if source.is_file():
                shutil.copyfile(source, staging / label)
        # .env 中的凭据由部署环境单独恢复。工作区状态与报告按文件保留。
        for name in STATE:
            src, dst = ROOT / name, staging / name
            if src.is_dir():
                shutil.copytree(src, dst, ignore=shutil.ignore_patterns("*.tmp"), symlinks=True)
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
        closing_directory = settings.closing_report.directory.resolve()
        if closing_directory.is_dir() and not closing_directory.is_relative_to((ROOT / "data/reports").resolve()):
            shutil.copytree(closing_directory, staging / "closing_archive", symlinks=True)
        files = {str(p.relative_to(staging)): digest(p) for p in staging.rglob("*")
                 if p.is_file() and not p.is_symlink()}
        manifest = staging / "manifest.json"
        manifest.write_text(json.dumps({"tables": hashes, "files": files, "replay": replay_inputs,
                                        "scoped_replay": scoped_inputs}, indent=2),
                            encoding="utf-8")
        bundle = staging / "backup.tar"
        with tarfile.open(bundle, "w") as archive:
            for name in [*files, "manifest.json"]:
                archive.add(staging / name, arcname=name, recursive=False)
        bundle.chmod(0o600)
        os.link(bundle, destination)
    return destination


def verify(settings, args, path: Path) -> None:
    replayed = []
    scoped_replayed = []
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(path, "r:") as archive:
        staging = Path(tmp)
        with archive.extractfile("manifest.json") as stream:
            manifest = json.load(stream)
        for name, expected in manifest["files"].items():
            member = archive.getmember(name)
            if not member.isfile() or Path(name).is_absolute() or ".." in Path(name).parts:
                raise ValueError("备份包含无效文件路径")
            output = staging / name
            output.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as stream, output.open("wb") as dst:
                shutil.copyfileobj(stream, dst)
            if digest(output) != expected:
                raise ValueError(f"校验失败：{name}")
        restore_db = "afc_restore_" + uuid4().hex
        db = settings.database
        with psycopg.connect(db.maintenance_dsn(), autocommit=True) as maint:
            maint.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(restore_db)))
            try:
                command(settings, args.pg_bin, "pg_restore", restore_db, "--exit-on-error",
                        "--no-owner", "--no-acl", str(staging / "database.dump"))
                with psycopg.connect(db.psycopg_dsn(database=restore_db)) as restored:
                    if fingerprint(restored, manifest["tables"]) != manifest["tables"]:
                        raise ValueError("恢复后的账本、计划或模拟仓校验不一致")
                    archived = manifest.get("replay", {})
                    selected = {*args.replay_batch, *map(int, archived)}
                    for batch_id in sorted(selected):
                        inputs = tickets(restored, batch_id)
                        if str(batch_id) in archived and inputs != archived[str(batch_id)]:
                            raise ValueError(f"恢复后的批次 {batch_id} 与归档票据不一致")
                    for name, expected in manifest.get("scoped_replay", {}).items():
                        if name not in manifest["files"]:
                            raise ValueError("独立日报重放缺少已校验的文件")
                        history = None
                        if "previous_revisions" in expected:
                            history = []
                            for version in sorted(set(expected["previous_revisions"].values())):
                                if not re.fullmatch(r"[0-9a-f]{64}", version):
                                    raise ValueError("独立日报历史版本编号无效")
                                path = Path(name).with_suffix("") / f"{version}.json"
                                if str(path) not in manifest["files"]:
                                    raise ValueError("独立日报重放缺少已校验的历史版本")
                                history.append(json.loads((staging / path).read_bytes()))
                        actual = scoped_receipt(restored, json.loads((staging / name).read_bytes()), history)
                        if actual != expected:
                            raise ValueError(f"恢复后的独立日报 {name} 与账本重放不一致")
                        scoped_replayed.append(actual)
                if selected:
                    clone = settings.model_copy(update={
                        "database": db.model_copy(update={"database": restore_db}),
                        "etf_plan": settings.etf_plan.model_copy(update={
                            "exchange_rules_path": staging / "exchange_rules.csv",
                            "corporate_actions_path": staging / "corporate_actions.csv",
                        }),
                    })
                    engine = create_db_engine(clone)
                    try:
                        for batch_id in sorted(selected):
                            result = replay_batch(clone, batch_id, engine=engine)
                            replayed.append({"batch_id": batch_id, "status": result["status"],
                                             "orders": len(result["orders"])})
                    finally:
                        engine.dispose()
            finally:
                maint.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(restore_db)))
    log = args.status_file or ROOT / "logs" / "account_restore_verified.json"
    log.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=log.parent, delete=False) as stream:
        json.dump({"archive": path.name, "database": settings.database.database,
                   "verified_at": datetime.now(UTC).isoformat(), "replay": replayed,
                   "scoped_replay": scoped_replayed}, stream)
    os.replace(stream.name, log)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("backup", "verify", "backup-and-verify"))
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--pg-bin", type=Path)
    parser.add_argument("--status-file", type=Path, help="恢复演练状态文件路径")
    parser.add_argument("--replay-batch", type=int, action="append", default=[], help="核对指定真实 ETF 批次及纸面回放")
    parser.add_argument("--replay-scoped", type=date.fromisoformat, action="append", default=[],
                        help="备份时指定独立日报决策日，默认选两套账本各自最新的可重放日报")
    args = parser.parse_args()
    if args.mode == "verify" and args.archive is None:
        parser.error("verify 必须提供 --archive")
    os.umask(0o077)
    settings = load_settings(args.config)
    path = args.archive if args.mode == "verify" else backup(settings, args)
    if args.mode != "backup":
        verify(settings, args, path)
    print(path)


if __name__ == "__main__":
    main()
