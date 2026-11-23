"""日报叙述落库（L3 收尾）的离线测试。

要证明的不是"模型写得好不好"，而是这几条**流程性质**：

1. 叙述真的和日报存在一起（第二天打开就能看到，不用再跑命令）；
2. 事实没变就不重复调用模型（同一批事实重算只是重复花钱）；
3. 事实变了会重算（旧叙述描述的是旧数据，不能拿它对新数据）；
4. 守卫拒收时**不会**把上一次通过的叙述删掉；
5. 叙述绝不写回 `content_json`——那是它的输入，写回去守卫就失真了。

全部用 SQLite 镜像 + 假网关，不连数据库、不联网。
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from sqlalchemy import Column, Date, MetaData, String, Table, Text, create_engine, insert, select

from app.llm import LLMResult
from app.llm import narrative as nar

DAY = date(2026, 10, 20)


class FakeGateway:
    """假网关：记录调用次数，返回预设结果（可临时换成"编造数字"的文本）。"""

    def __init__(self, text: str = "市场温度 41.5，处于均衡档位。", ok: bool = True) -> None:
        self.calls = 0
        self.text = text
        self.ok = ok

    def complete(self, task: str, payload=None, *, trade_date=None) -> LLMResult:  # noqa: ARG002
        self.calls += 1
        if not self.ok:
            return LLMResult(task="narrative", fallback=True, error="HTTP 503：busy")
        return LLMResult(task="narrative", text=self.text, model="deepseek-chat", prompt_version="v1")


REPORT_METADATA = MetaData()

#: daily_reports 的 SQLite 镜像（含 015 新增的三列）。
#: 必须是**模块级单例**：每次调用都新建 Table 会让 SQL 里出现两个同名 FROM。
REPORT_TABLE = Table(
    "daily_reports",
    REPORT_METADATA,
    Column("trade_date", Date, primary_key=True),
    Column("content_json", Text),
    Column("content_md", Text),
    Column("narrative_md", Text),
    Column("narrative_json", Text),
    Column("narrative_at", String(32)),
    Column("created_at", String(32)),
)


@pytest.fixture
def report_engine():
    engine = create_engine("sqlite://")
    REPORT_METADATA.create_all(engine)
    yield engine
    engine.dispose()


def _seed(engine, facts: dict, day: date = DAY) -> None:
    with engine.begin() as conn:
        conn.execute(
            insert(REPORT_TABLE).values(
                trade_date=day,
                content_json=json.dumps(facts, ensure_ascii=False),
                content_md="# 每日投资报告",
            )
        )


def _content_json(engine, day: date = DAY) -> str:
    with engine.connect() as conn:
        return (
            conn.execute(select(REPORT_TABLE.c.content_json).where(REPORT_TABLE.c.trade_date == day)).scalar()
            or ""
        )


FACTS = {"市场温度": 41.5, "建议": "均衡", "账户权益": 41234.56}


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------


def test_render_section_is_empty_when_no_text() -> None:
    assert nar.render_narrative_section("") == ""
    assert nar.render_narrative_section("   ") == ""


def test_render_section_has_heading_and_footnote() -> None:
    section = nar.render_narrative_section("市场温度 41.5，处于均衡档位。")

    assert section.startswith("## 今日要点")
    assert "市场温度 41.5" in section
    # 读者必须知道这段是机器写的、以及它凭什么可信
    assert "数字守卫" in section


# ---------------------------------------------------------------------------
# 事实指纹
# ---------------------------------------------------------------------------


def test_facts_signature_is_stable_and_order_independent() -> None:
    a = {"x": 1, "y": {"z": 2}}
    b = {"y": {"z": 2}, "x": 1}

    assert nar.facts_signature(nar.facts_payload(a)) == nar.facts_signature(nar.facts_payload(b))


def test_facts_signature_changes_when_facts_change() -> None:
    base = nar.facts_signature(nar.facts_payload({"score": 41.5}))
    changed = nar.facts_signature(nar.facts_payload({"score": 42.0}))

    assert base != changed


# ---------------------------------------------------------------------------
# 落库流程
# ---------------------------------------------------------------------------


def test_save_writes_narrative_into_the_report_row(report_engine) -> None:
    _seed(report_engine, FACTS)

    outcome = nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=FakeGateway())

    assert outcome["status"] == "saved"
    record = nar.load_narrative(object(), DAY, engine=report_engine)
    assert record is not None
    assert record["ok"] is True
    assert "市场温度 41.5" in record["narrative_md"]
    assert record["model"] == "deepseek-chat"
    assert record["facts_sha"] == nar.facts_signature(nar.facts_payload(FACTS))


def test_narrative_never_written_back_into_facts(report_engine) -> None:
    """content_json 是叙述的输入。写回去 = 下次叙述引用自己的输出 = 守卫失效。"""
    _seed(report_engine, FACTS)
    before = _content_json(report_engine)

    nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=FakeGateway())

    assert _content_json(report_engine) == before


def test_same_facts_do_not_call_model_twice(report_engine) -> None:
    _seed(report_engine, FACTS)
    gateway = FakeGateway()

    first = nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=gateway)
    second = nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=gateway)

    assert (first["status"], second["status"]) == ("saved", "unchanged")
    assert gateway.calls == 1  # 第二次复用，不花钱


def test_changed_facts_trigger_regeneration(report_engine) -> None:
    """事实变了，旧叙述就不再是对这批数据的描述——必须重算。"""
    _seed(report_engine, FACTS)
    gateway = FakeGateway()
    nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=gateway)

    with report_engine.begin() as conn:
        conn.execute(
            REPORT_TABLE.update()
            .where(REPORT_TABLE.c.trade_date == DAY)
            .values(content_json=json.dumps({"市场温度": 55.0}, ensure_ascii=False))
        )
    gateway.text = "市场温度 55.0，偏热。"
    outcome = nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=gateway)

    assert outcome["status"] == "saved"
    assert gateway.calls == 2
    assert "55.0" in outcome["narrative_md"]


def test_rejected_narrative_keeps_the_previous_one(report_engine) -> None:
    """守卫拒收时不能把"昨天还能看到的一段话"删掉。"""
    _seed(report_engine, FACTS)
    good = FakeGateway()
    nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=good)

    bad = FakeGateway(text="市场温度 99.9，建议满仓。")
    outcome = nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=bad, force=True)

    assert outcome["status"] == "kept_previous"
    record = nar.load_narrative(object(), DAY, engine=report_engine)
    assert "41.5" in record["narrative_md"]
    assert "99.9" not in record["narrative_md"]
    assert "数字守卫拒绝" in (record.get("last_error") or "")


def test_first_rejection_leaves_no_section(report_engine) -> None:
    _seed(report_engine, FACTS)

    outcome = nar.narrate_and_save(
        object(), DAY, engine=report_engine, gateway=FakeGateway(text="市场温度 99.9。")
    )

    assert outcome["status"] == "rejected"
    assert outcome["narrative_md"] == ""
    record = nar.load_narrative(object(), DAY, engine=report_engine)
    assert record["ok"] is False
    assert record["violations"] == ["99.9"]


def test_unavailable_model_is_reported_not_faked(report_engine) -> None:
    _seed(report_engine, FACTS)

    outcome = nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=FakeGateway(ok=False))

    assert outcome["status"] == "unavailable"
    assert outcome["narrative_md"] == ""


def test_no_report_day_returns_no_report(report_engine) -> None:
    outcome = nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=FakeGateway())

    assert outcome["status"] == "no_report"
    assert nar.load_narrative(object(), DAY, engine=report_engine) is None


def test_force_regenerates_even_when_unchanged(report_engine) -> None:
    _seed(report_engine, FACTS)
    gateway = FakeGateway()
    nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=gateway)

    outcome = nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=gateway, force=True)

    assert outcome["status"] == "saved"
    assert gateway.calls == 2


# ---------------------------------------------------------------------------
# 与日报渲染的衔接
# ---------------------------------------------------------------------------


def test_narrative_is_inserted_at_the_top_of_the_report() -> None:
    """它的作用就是替代逐节读台账——放在后面等于没有。"""
    from app.analysis import render_report_markdown
    from app.schemas import DailyReport

    report = DailyReport(trade_date=DAY)
    body = render_report_markdown(report, narrative_md="## 今日要点（机器叙述）\n\n温度 41.5。\n")

    lines = [line for line in body.splitlines() if line.startswith(("# ", "## "))]
    assert lines[0].startswith("# 每日投资报告")
    assert lines[1].startswith("## 今日要点")


def test_report_without_narrative_has_no_extra_section() -> None:
    from app.analysis import render_report_markdown
    from app.schemas import DailyReport

    body = render_report_markdown(DailyReport(trade_date=DAY))

    assert "今日要点" not in body


def test_action_checklist_splits_long_holdings_and_short_orders() -> None:
    """日报开头的清单要能一眼分出「长线次日执行」和「短线到价挂单」。"""
    from app.analysis import render_report_markdown
    from app.schemas import DailyReport

    plan = {
        "market_score": 41.5,
        "holdings": [
            {
                "code": "600011",
                "name": "华能国际",
                "asset_type": "stock",
                "action": "reduce",
                "reason": "权重偏离",
                "plan": {"entry_trigger": 8.0, "shares": 100, "amount": 800},
            }
        ],
        "stocks": [
            {
                "code": "000001",
                "name": "平安银行",
                "asset_type": "stock",
                "action": "buy",
                "entry_trigger": 12.0,
                "shares": 500,
                "amount": 6000,
                "stop_price": 11.5,
                "take_profit": [{"label": "+1ATR", "price": 13.0}],
            }
        ],
        "funds": [],
    }
    body = render_report_markdown(DailyReport(trade_date=DAY, trade_plan=plan))

    assert "今日操作清单" in body
    assert "长线 · 持仓/基金" in body
    assert "短线 · 条件单" in body
    assert "到 **12.000** 买 500.00 股" in body
    assert "到 **8.000** 卖 100.00 股/份" in body
    assert body.index("今日操作清单") < body.index("3.1 现有持仓调仓建议")


def test_action_checklist_says_no_action_when_plan_is_empty() -> None:
    from app.analysis import render_report_markdown
    from app.schemas import DailyReport

    body = render_report_markdown(
        DailyReport(trade_date=DAY, trade_plan={"stocks": [], "funds": [], "holdings": []})
    )

    assert "今日无需操作" in body


def test_maybe_narrate_is_off_by_default_and_never_breaks_the_report() -> None:
    """叙述是增益：配置没开就不调用；调用炸了也只返回空串。"""
    import app.analysis as analysis

    # 没配置 narrative_in_report → 默认关闭，连库都不碰
    assert analysis._maybe_narrate(object(), DAY, FACTS, enabled=None, force=False) == ""
    assert analysis._maybe_narrate(object(), DAY, FACTS, enabled=False, force=False) == ""

    from app.config import LLMSettings

    assert LLMSettings().narrative_in_report is False  # 默认关闭：每次叙述都要联网花钱

    def _raise(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError("模拟叙述链路炸了")

    import app.llm.narrative as narrative_module

    original = narrative_module.narrate_and_save
    narrative_module.narrate_and_save = _raise
    try:
        assert analysis._maybe_narrate(object(), DAY, FACTS, enabled=True, force=False) == ""
    finally:
        narrative_module.narrate_and_save = original


# ---------------------------------------------------------------------------
# 正文拼接（重算不能让日报出现两段"今日要点"）
# ---------------------------------------------------------------------------


def test_splice_inserts_before_the_first_section() -> None:
    md = "# 标题\n\n> 说明\n\n## 一、市场温度\n\n内容\n"
    section = nar.render_narrative_section("温度 41.51。")

    spliced = nar.splice_narrative(md, section)

    assert spliced.index("## 今日要点") < spliced.index("## 一、市场温度")
    assert spliced.count("## 今日要点") == 1


def test_splice_replaces_the_previous_section() -> None:
    md = "# 标题\n\n## 今日要点（机器叙述 · 数字守卫已校验）\n\n旧的说明 1.0。\n\n> 脚注\n\n## 一、市场温度\n\n内容\n"
    section = nar.render_narrative_section("新的说明 2.0。")

    spliced = nar.splice_narrative(md, section)

    assert spliced.count("## 今日要点") == 1
    assert "旧的说明" not in spliced
    assert "新的说明" in spliced
    assert "## 一、市场温度" in spliced


def test_splice_with_empty_section_only_removes() -> None:
    md = "# 标题\n\n## 今日要点\n\n旧说明\n\n## 一、市场温度\n"

    spliced = nar.splice_narrative(md, "")

    assert "今日要点" not in spliced
    assert "## 一、市场温度" in spliced


def test_saving_twice_keeps_one_section_in_content(report_engine) -> None:
    """重算一次就多一段的话，日报会变成"同一天的三种说法"。"""
    _seed(report_engine, FACTS)
    gateway = FakeGateway()
    nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=gateway)

    gateway.text = "市场温度 41.5，仓位建议均衡。"
    nar.narrate_and_save(object(), DAY, engine=report_engine, gateway=gateway, force=True)

    with report_engine.connect() as conn:
        md = (
            conn.execute(select(REPORT_TABLE.c.content_md).where(REPORT_TABLE.c.trade_date == DAY)).scalar()
            or ""
        )
    assert md.count("## 今日要点") == 1
