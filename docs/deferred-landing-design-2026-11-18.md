# 延后项落地设计（2026-11-18）

> 范围来源：`docs/flow-audit-2026-11-17.md` §7「本轮明确延后」五组。
> 用户指令：**全部落地实现**。本文是落地前的口径与修法设计，遵循
> 「先改文档 → 再改代码 → 再重跑受影响评测」。所有数字均为本机实测，
> 探针脚本在交付前删除，结论以本文与迁移脚本为准。

---

## 0 结论速览

| 组 | 延后项 | 实测结论 | 落地动作 |
| --- | --- | --- | --- |
| 1 | efinance 成交量差 100 倍 | 东财系接口返回**手**，新浪兜底返回**股/份**；库内契约是股/份 | 适配层**按接口**换算 + 迁移 022 归一存量 62,029 行 |
| 2 | 看门狗「自动重来」死代码 | `_stop` 与用户停止按钮共用，`jobs.py:438` 永不可达 | 拆 `_abort` 事件 + 有界自动重来 + 诚实文案 |
| 3 | SSE 每连接独占线程 600s | **两层**根因：同步生成器每连接占满一个 anyio 工作线程；改异步后每连接仍各自重算同一份快照（`task_snapshot` 单次 ≈2000ms） | 异步生成器 + **进程级共享快照 hub**（单飞 + TTL），三组压测定容量（§4.3） |
| 4 | ETF 遗留 none 双键 38,130 行 | 其中 **16,074 行是 qfq 没有的日期**，盲删会丢历史；qfq 全历史可覆盖 | 先修 ETF 补数 → 回补 qfq → 归档 → 迁移 023 只删被覆盖行 |
| 5 | P2 展示与口径五项 | 五处均在现网代码中复现 | 逐项修复，不改评分/风控数值口径 |

附带发现（同子系统、同一轮修）：ETF 补数东财链路**列名不匹配**导致静默写 0 行 /
`KeyError('date')`；efinance ETF 不复权链路把**基金净值帧**当日线产出 3,533 条
`close=None` 的空 bar；efinance 指数链路两种 secid 写法都取不到数据。

落地过程中新查出并同轮修掉的缺陷（编号接审计报告；#26–#28 详见 §2.7，#29 详见 §9，#30 详见 §10）：

| 编号 | 缺陷 | 影响 |
| --- | --- | --- |
| #26 | ETF 补数把**盘中快照**当日线落库 | 当日未收盘的价/量被当成确认日线，污染评分与模拟仓结算 |
| #27 | 行情页**池外**标的资产类型误判为 `stock` | ETF 按股票精度显示、徽章错、`<select>` 与图表不是同一标的 |
| #28 | 模拟仓把**计划天数**当**已推进天数** | 启动摘要/任务台账假报进度（计划补 4 天、实际推进 0 天也报 4） |
| #29 | 行情图**成交量柱**中心偏离蜡烛轴 `slot*0.15` | x 偏移写 `min(3, slot/2)`、宽度写 `min(6, slot*0.7)`，n>139 时整排柱子左偏（n=250 实测 0.499px） |
| — | 测试隔离泄漏：CLI 测试把 `AFC_CONFIG_FILE` 留在进程环境 | 开 `RUN_DB_TESTS=1` 跑全量时，后续 `load_settings()` 读到 port=1 的临时配置 → 1 例假失败 |

---

## 1 成交量单位：手 → 股/份

### 1.1 契约与实测

库内唯一单位由 schema 声明：`app/models.py:126`
`Column("volume", BIG_MONEY, comment="成交量（股/份）")`。
因此「手」入库是**违反既有契约**，修它不是新增口径。

三源同日对拍（2026-11-13 / 11-16 / 11-17，本机实测）：

| 代码 | 源 | 11-17 volume | 11-17 amount（元） | amount/(volume×close) |
| --- | --- | --- | --- | --- |
| 600011 | akshare 东财 | 745,191 | 581,566,394 | 99.42 |
| 600011 | baostock | 74,519,121 | 581,566,394.07 | 0.994 |
| 600011 | efinance | 745,191 | 581,566,394 | 99.42 |
| 600011 | akshare **新浪** | 74,519,121 | 581,566,394 | 0.994 |
| 000001 | akshare 东财 / baostock | 1,720,412 / 172,041,221 | 2,104,476,094 | 99.86 / 0.999 |
| 510300 | akshare 东财 / baostock | 20,078,506 / 2,007,850,609 | 8,114,734,031 | 99.99 / 1.000 |
| 510300 | akshare **新浪** | 2,007,850,609 | 8,114,734,031 | 1.000 |
| 000300 | akshare 东财 / baostock | 179,262,855 / 17,926,285,500 | 409,477,157,763 | 0.574 / 0.0057 |
| 000300 | akshare **新浪** | 17,926,285,500 | — | — |

**换算系数 = 100，且只属于东财系接口**：
`ak.stock_zh_a_hist` / `ak.fund_etf_hist_em` / `ak.index_zh_a_hist`、
`ef.stock.get_quote_history` / `ef.fund.get_quote_history`。
新浪兜底（`stock_zh_a_daily` / `fund_etf_hist_sina` / `stock_zh_index_daily`）
实测已是股/份，**再乘 100 就是把正确数据改错**。按源一刀切是错的。

### 1.2 存量普查（daily_bars，17,235,361 行）

按 source × adjust：baostock qfq 16,267,486／akshare qfq 921,790／
efinance qfq 492／(null) none 33,862／baostock none 11,731。

**判据选择**：`amount/(volume×close)` 的**逐行**阈值不可用——qfq 行的 close 是
复权价、amount/volume 是原始值，复权因子会把比值放大。实测按逐行 [50,150]
命中 34,392 行，其中 000002（万科）等 7 个代码的 1,111 行其实是**股**
（该代码 min_ratio=0.925、max_ratio=6512，老行复权因子极小）。

改用**按代码的 min_ratio**：前复权把最后一个交易日锚定到原价（a=1），
所以一个代码序列里的最小比值就是单位指示器（股≈1，手≈100）。

**全 source 实测分桶**（判据 `GROUP BY source, code`，三值均 > 0；
早先只普查 akshare/efinance 得到 242 组 / 860,251 行，把 baostock 与
NULL-source 一起算进来后桶分布如下，可判合计 5,341 组 / 16,787,757 行）：

| min_ratio 桶 | 组数 | 行数 | 判定 |
| --- | --- | --- | --- |
| < 2 | 5,280 | 16,721,513 | 股/份，**不动** |
| 2 ~ 50 | 2 | 3,880 | baostock 600416 / 600406，**不动**（见下） |
| 50 ~ 150 | 21 | 62,029 | 手，**×100** |
| ≥ 150 | 38 | 335 | 全部是 **NaN 组**（非真实比值），见 §1.5 |

2~50 桶不是「存疑的手」：600416 序列止于 2021-03-31、600406 止于 2012-01-04，
长期停牌/退市后再无新行，前复权锚点停在过去，min_ratio 因此 > 2。
**真源对拍证实是股**：用修好后的适配层重取，各 400 个同日重叠，
库内 volume / live volume 恒为 **1.0000**（若是手应为 0.0100）。

21 个代码（akshare 20 个 61,537 行 + efinance 1 个 492 行）：
600731、600730、600778、600777、600567、002062、002566、002564、603108、
603103、603110、510300、600901、002959、920000、920001、920271、920273、
920121、920119、920002(efinance)。全部行 `volume/amount/close` 均非空且 > 0
（62,029/62,029 可判），**且无一行是 NaN / NULL / ≤0**（SQL 实测三项计数均为 0），
无残留歧义行。

跨源硬证据：510300 的 2,129 行 akshare 与 baostock 同日重叠，
比值**恒为 0.010000**、成交额逐日完全相同。其余 20 个代码 baostock 无同日数据
（bs_rows 0~93，多为 0；920xxx 为北交所，baostock 不覆盖），
故以 min_ratio 判据 + **修好后重新取数对拍**作为验证（见 1.4）。

**混合单位序列核查（min 判据会不会漏掉手）**：同一 source 下可能混写
东财（手）与新浪（股）两条链路的行，此时 min_ratio≈1 会把整组判成股。
实测这类「混合嫌疑组」（min_r<2 但组内有 ratio∈[50,150] 的行）共 **7 组 /
1,111 行**，全部是 akshare：000002(305)、000008(252)、000007(221)、
600276(130)、600256(110)、600157(51)、000006(42)。它们与 baostock 无同日重叠，
改用**真源对拍**：各取 400 个同日重叠，库内/live 比值恒为 **1.0000**
（≈0.01 的 0 行）——**确认是股，判据没有漏**。这些行的 ratio 落在 [50,150]
是复权因子放大所致（000002 max_ratio 6512），不是单位问题。

### 1.3 修法

**(a) 适配层按接口换算**（纯函数 + 单测）

`app/data/sources/base.py` 新增：

```python
VOLUME_LOT_SIZE = 100  # 东财系接口 1 手 = 100 股（ETF 为 100 份）

def lots_to_shares(frame: pd.DataFrame) -> pd.DataFrame:
    """把东财系接口的「手」换算成库内契约的「股/份」。只用于东财链路。"""
```

- 输入是 `normalize_frame` 之后的帧（volume 已 float 化，缺失为 NaN）；
- 无 volume 列 / 空帧原样返回；NaN 保持 NaN（不填 0、不猜）；
- 不改 amount（三源实测一致，单位是元）。

调用点（**只在东财链路**）：
- `akshare_source._fetch_stock_bars` 链路 1（`stock_zh_a_hist`）；
- `akshare_source._fetch_etf_bars` 链路 1（`fund_etf_hist_em`）；
- `akshare_source._fetch_index_bars` 链路 1（`index_zh_a_hist`）；
- `efinance_source.fetch_daily_bars` 的 stock / index / ETF 三条路径；
- `etf_backfill.fetch_etf_history` 东财分支（见 §2.3）。
新浪/腾讯兜底链路**不加**。

**(b) 存量归一：迁移 `022_volume_unit_lots_to_shares.sql`**

```sql
-- 归档被改行的原值（回滚唯一依据，不靠反向判据）
CREATE TABLE IF NOT EXISTS daily_bars_volume_archive (
    code VARCHAR(32) NOT NULL, trade_date DATE NOT NULL, adjust VARCHAR(8) NOT NULL,
    old_volume NUMERIC(24,4), archived_at TIMESTAMP NOT NULL DEFAULT now(),
    PRIMARY KEY (code, trade_date, adjust)
);
-- 按代码 min_ratio ∈ [50,150] 判定为「手」的序列，整段 ×100
```

- 判据在 SQL 内动态计算（`GROUP BY source, code HAVING MIN(...) BETWEEN 50 AND 150`），
  不写死代码清单，测试库/其它环境同样适用；
- 先归档后更新，同一事务；幂等：归档表已有主键则跳过该行（`ON CONFLICT DO NOTHING`
  + 只更新未归档行），重复执行不会二次放大；
- 回滚 `migrations/rollback/022_down.sql`：按归档表逐行还原 `old_volume`，
  然后删归档表。**不靠「除以 100」反推**（那会误伤本来就是股的行）。

**(c) 文档口径**：`app/web/api_pages.py:47` 的
「成交量（数据库原值，未换算手/股）」改为「成交量（股/份，与 schema 一致）」；
`docs/TRADING_STANDARDS.md` 补一条数据单位口径。

### 1.4 验证

1. 单测：`lots_to_shares` 的换算/缺列/NaN/空帧；适配层**东财乘、新浪不乘**
   （用 monkeypatch 假帧断言两条链路各自的 volume）；
2. 迁移前后对账（**全量逐组，不抽样**）：迁移前按与 022 完全相同的判据
   标出「将被改的行」，据此**独立预测**每个 `(source, code, adjust)` 组
   迁移后的 `count / sum / min / max(volume)`；迁移后实测值与预测值用
   Decimal 精确比对（5,380 组全覆盖）。另校验：总行数不变、
   归档行数 == 被改行数、每条归档行 `volume == old_volume * 100`、
   归档无孤儿键、其余 6 列的全表 clean 合计一字不变；
3. **真源对拍**：迁移后用修好的适配层重取这 21 个代码的日线，
   同日 volume 与库内值一致（东财原始值 ×100 == 库内值）；
4. 回滚演练（隔离库 `ashare_fund_drill022`，跑完即删）：合成 19 行覆盖
   判据每条分支——手组 / 股组 / 混合嫌疑组（min<2 但含 ratio∈[50,150]）/
   边界组（2~50 与 ≥150）/ 同代码换源后的另一段日期 / NULL 值行 /
   `none` 口径的手组与股组 / 双 NaN 行 / 单列 NaN 行。
   断言「该改的改了、不该改的一行没动、归档==被改、重复执行改 0 行、
   回滚逐行还原」，022 与 025 各自单跑 + 顺序合跑再逐个回滚，**24 项全通过**；
5. 全量 pytest + ruff + check_schema（新增归档表必须同步 `app/models.py`）。

### 1.5 附带发现：`volume/amount/pct_chg` 里存着 numeric NaN（随本轮修）

普查 min_ratio 时发现 38 个组的比值是 **NaN** 而不是数字。根因不是判据，
是库里真的存了 Postgres 的 `'NaN'::numeric`。**逐列**普查（迁移前实测）：

| 列 | NaN 行数 | 迁移前 NULL 行数 |
| --- | --- | --- |
| `volume` | **9,027** | 4 |
| `amount` | **9,027**（与 volume 完全同一批） | 4 |
| `pct_chg` | **9,006**（是上面那批的子集） | 860,271 |
| `open/high/low/close` | 0 | 0 |
| 含任一 NaN 的行 | **9,027** | — |

分布：全部 `baostock` + `qfq`（停牌日无成交）；`pct_chg` 的 NaN 跨
1993-09-17 ~ 2026-11-13。迁移 022 的 21 个目标组内 NaN **0 行**，
两个迁移互不干扰。

> 口径纠正：本节初稿写的是「`pct_chg = NaN` 0 行」，那是**未经核验的外推**——
> 当时的普查脚本只查了 volume/amount/open/high/low/close 六列。
> 迁移前补做逐列普查才发现 `pct_chg` 也有 9,006 行 NaN，已按实测改写本节
> 与 `025` 脚本头。025 的 SQL 本来就覆盖全部 7 列，无需改语句。

**为什么是缺陷**：Postgres 里 NaN **比任何数都大**，
`SUM(volume)`/`AVG(volume)` 只要碰上一个 NaN 整组结果就是 NaN；
`NaN > 0` 为真，所以「三值均 > 0」的过滤挡不住它。
应用侧 `app/analysis/gates.py:124` 的 `all(v >= 0 for v in volumes[-20:])`
遇到 NaN 为假 → 量能检查被**静默跳过**（`volume_ok` 保持 True）。

**根因在写库边界**：`normalize_frame` 用 `.map(to_float)` 把缺失转成 None，
但 pandas 随后按 float64 推断 dtype，**又把 None 变回 NaN**；
`frame_to_bars` / `frame_to_navs` 原样透传 → 入库成 `'NaN'::numeric`。
`to_float` 本身是对的（NaN→None），错在出口没再过一次。

修法：
1. `frame_to_bars` / `frame_to_navs` 的每个数值字段出口过 `to_float`，
   NaN 一律落成 None（入库 NULL）。**不填 0、不猜**；
2. 单测两条（日线 + 净值），并**证伪**：把 `to_float` 换成恒等复现旧行为，
   两条断言都失败（`assert nan is None`），恢复后全绿；
3. 存量迁移 `025_daily_bars_nan_to_null.sql`：把 7 列里的 NaN 改成 NULL，
   先归档受影响键与「哪些列是 NaN」到 `daily_bars_nan_archive`，
   幂等（重复执行改 0 行），回滚 `rollback/025_down.sql` 按归档逐列还原。

**行为影响（逐条实测，不是推断）**：

* `volume` / `amount`：**零**。`gates._numeric_series` 对 NULL 会因
  `float(None)` 抛 TypeError 返回 None，对 NaN 返回含 nan 的列表；
  两条路径最终都让 `volume_ok = True`。`market_score._load_bars` 用
  `pd.to_numeric(errors="coerce")`，两者都变成 NaN。
* `pct_chg`：情绪因子的**分数不变**——`score_sentiment` 早就用
  `pct.notna()` 把 NaN 排除在上涨/下跌/涨停统计之外。变的是 `len(frame)`
  这个「样本够不够 20 只」的门槛计数：NaN 行以前能通过 SQL 的
  `pct_chg IS NOT NULL` **凑数**，却不贡献任何有效样本。实测：

  | 项 | 实测 |
  | --- | --- |
  | 样本数变小的交易日 | 8,690 天（最多掉 277 只：2026-04-29 5194→4917） |
  | 门槛从「≥20」翻到「<20」的日子 | **66 天，全部在 1992-05-07 ~ 1992-08-06** |
  | NaN 行遮蔽同代码同日有效行 | **0 对**（全历史） |
  | 最新交易日 2026-11-17 | 159 → 159，NaN 中标 0 行，**无变化** |

  即：这是把门槛**变诚实**（以前不足 20 只有效样本的日子靠 NaN 行冒充达标），
  而不是让情绪分变差；当前在用的最新交易日完全不受影响。
* 附带：这 9,006 行 `pct_chg` 变 NULL 后进入 `scripts/backfill_pct_chg.py`
  的可回填范围（该脚本只填 `pct_chg IS NULL`）。**本轮不跑回填**（见 §8）。

因此 §8「不动 baostock 存量」的边界在此**明确修订**：单位换算仍不动
baostock 的 16,267,486 行，但这 9,027 行的 NaN→NULL 属于数据表示修正，
不涉及单位、不涉及价格、可逐行回滚。

---

## 2 ETF 遗留 none 双键存量

### 2.1 普查（实测）

- ETF none 38,130 行 / 13 个代码；qfq 22,463 行 / 14 个代码；双键代码 11 个。
- none 行来源：`source IS NULL` 33,862 行（2005-02-23 ~ 2026-10-15）、
  baostock 4,268 行（2018-01-02 ~ 2026-10-22）。
- **none ∩ qfq 同 code 同日 = 22,056 行**，其中 9,438 行 close 差异 > 0.0005
  （不复权 vs 前复权的真实除息差异，不是脏数据）。
- **none 独有 = 16,074 行**（qfq 没有这些日期）：

| 代码 | none 独有 | 起 | 止 |
| --- | --- | --- | --- |
| 518800 | 3,211 | 2013-07-29 | 2026-10-15 |
| 510050 | 3,130 | 2005-02-23 | 2017-12-29 |
| 512100 | 2,413 | 2016-11-04 | 2026-10-15 |
| 159915 | 1,474 | 2011-12-09 | 2017-12-29 |
| 510300 | 1,365 | 2012-05-28 | 2017-12-29 |
| 510500 | 1,168 | 2013-03-15 | 2017-12-29 |
| 511010 | 1,155 | 2013-04-09 | 2017-12-29 |
| 518880 | 1,082 | 2013-07-29 | 2017-12-29 |
| 159934 | 989 | 2013-12-16 | 2017-12-29 |
| 511260 | 87 | 2017-08-24 | 2017-12-29 |

- **512100 / 518800 完全没有 qfq 行**（qfq_rows=0）。盲删 38,130 行会让这两只
  ETF 历史归零、并丢掉另外 8 只的 2005~2017 年段。
- `sync_state`：510300 / 510500 各有 `etf_daily` 的 none 与 qfq 两个键
  （none 水位停在 2026-10-22，qfq 到 2026-11-17）。

### 2.2 qfq 覆盖能力（实测，决定「能不能删」）

全历史 qfq 取数（2004-01-01 ~ 2026-11-17）：

| 代码 | baostock qfq | akshare 东财 qfq | none 独有起点 |
| --- | --- | --- | --- |
| 510050 | 5,282 行，2005-02-23 起 | 5,282 行，2005-02-23 起 | 2005-02-23 |
| 512100 | 2,437 行，2016-11-04 起 | 2,436 行，2016-11-04 起 | 2016-11-04 |
| 518800 | 3,234 行，2013-07-29 起 | 3,234 行，2013-07-29 起 | 2013-07-29 |

结论：**qfq 能覆盖到 none 的最早日期**，现有 qfq 行只从 2018 年起是同步窗口
造成的，不是数据源上限。因此清理路径是「先回补、再删被覆盖行」，不是盲删。

### 2.3 附带发现：ETF 补数东财链路是坏的（必须先修）

`app/data/etf_backfill.py`：
- `fetch_etf_history` 东财分支返回**中文列名**帧
  （实测 `['日期','开盘','收盘','最高','最低','成交量','成交额',...]`，3,517 行）；
- `_save_bars` 按 `item.get("date")` 取值 → **能取到 date 的行数 = 0 / 3517**，
  即静默写 0 行；
- `compute_interval_returns` 直接 `data["date"]` → **`KeyError: 'date'`**（实测抛出）。

所以「ETF 补数」走东财时要么静默无写入、要么在算区间收益时炸；
库里 33,862 行 `source IS NULL` 的 none 行正是**新浪分支**（英文列名）写进来的，
而 `_save_bars` 从来不写 `source` 列 → 溯源信息缺失。

修法（同一子系统，随本轮一起落地）：
1. `fetch_etf_history` 统一返回**归一化列名**的帧（复用 `normalize_frame`），
   两条链路出口一致；东财分支同时做 §1 的手→股换算；
2. `_save_bars` 写入 `source`，不再留 NULL。取值用**适配器名 `akshare`**，
   与库内既有取值一致（baostock/akshare/efinance）——不新造 `akshare_em` /
   `akshare_sina` 这类值，否则按 source 分组的普查与降级统计会分裂。
   「东财还是新浪」由 `adjust`（qfq=东财复权 / none=新浪降级）与
   `report.notes` 承载，口径降级本来就在那里如实披露；
3. `compute_interval_returns` 只吃归一化帧（`trade_date`/`close`），
   缺列时明确报错而不是 KeyError；
4. 单测覆盖「中文列名帧 → 归一化 → 落库行 dict」全链路，断言 date/close/volume
   都取到值且 volume 已 ×100。

### 2.4 清理顺序（不可交换）

1. 修 §2.3，跑 ETF 补数对 13 个有 none 行的代码取**全历史 qfq**；
2. 逐代码实测覆盖率：`none 独有行数（回补后）`，只有被 qfq 覆盖的日期才允许删；
3. 迁移 `023_etf_drop_redundant_none.sql`：
   - 建 `daily_bars_none_archive`（与 `daily_bars` 同列 + `archived_at`），
     把**将被删除的行整行归档**；
   - `DELETE` 条件严格限定：ETF 代码 + `adjust='none'` +
     **存在同 code 同 trade_date 的 qfq 行**；
   - 删除 `sync_state` 中这些代码的 `etf_daily/none` 键（qfq 键已在推进，
     none 键留着会让同步豁免/水位判断读到陈旧口径）；
   - 幂等：重复执行删 0 行；归档表 `ON CONFLICT DO NOTHING`。
4. 回滚 `migrations/rollback/023_down.sql`：从归档表整行插回 `daily_bars`
   （`ON CONFLICT (code,trade_date,adjust) DO NOTHING`，不覆盖回补后的 qfq），
   并恢复被删的 `sync_state` none 键（归档到 `sync_state_none_archive`）。
5. **未被覆盖的 none 行保留**（若回补后仍有），并在交付里如实报数；
   `api_pages.py:490-494` 的 none 兜底路径继续为这些日期服务。

### 2.5 验证

- 迁移前后：ETF qfq 行数增加 = 回补行数；none 行数减少 = 被覆盖行数；
  **每只 ETF 的「可用历史起点」不得晚于迁移前**（逐代码 min(trade_date) 对账）；
- 512100 / 518800 迁移后必须有 qfq 行且起点 ≤ 原 none 起点；
- `sync_state` 中 ETF 的 `etf_daily` 只剩 qfq 键（或如实披露残留）；
- Market 页 ETF K 线、模拟仓 ETF 回放、`/api/freshness` 执行层水位实测正常；
- 隔离测试库跑 023 → 023_down，行数与内容逐行还原。

### 2.6 落地结果（实测，2026-11-18）

**第一步：全历史 qfq 回补（先补后删）**

13 个代码请求 13 / 取到 13 / 失败 0；`daily_bars` 17,235,361 → 17,251,511
（**净增 16,150 行**，upsert 触达 38,441 行），13 个代码的区间收益同步更新。
逐代码对账（`none_only` = none 有而 qfq 没有的日期数）：

| 代码 | none 独有 前→后 | qfq 行数 前→后 | qfq 起点 前→后 |
| --- | --- | --- | --- |
| 159915 | 1,474 → **0** | 2,152 → 3,627 | 2018-01-02 → 2011-12-09 |
| 159934 | 989 → **0** | 2,150 → 3,142 | 2018-01-02 → 2013-12-16 |
| 159972 | 0 → 0 | 1,701 → 1,704 | 2019-11-08（不变） |
| 510050 | 3,130 → **0** | 2,152 → 5,283 | 2018-01-02 → 2005-02-23 |
| 510300 | 1,365 → **0** | 2,152 → 3,518 | 2018-01-02 → 2012-05-28 |
| 510500 | 1,168 → **0** | 2,152 → 3,321 | 2018-01-02 → 2013-03-15 |
| 511010 | 1,155 → **0** | 2,152 → 3,317 | 2018-01-02 → 2013-03-25 |
| 511260 | 87 → **0** | 2,152 → 2,240 | 2018-01-02 → 2017-08-24 |
| 511270 | 0 → 0 | 1,934 → 1,937 | 2018-11-22（不变） |
| 512100 | 2,413 → **0** | **0 → 2,437** | 无 → 2016-11-04 |
| 518800 | 3,211 → **0** | **0 → 3,235** | 无 → 2013-07-29 |
| 518880 | 1,082 → **0** | 2,150 → 3,235 | 2018-01-02 → 2013-07-29 |
| 588000 | 0 → 0 | 1,456 → 1,457 | 2020-11-16（不变） |

**13/13 代码的「none 独有」归零**，每只的可用历史起点都**不晚于**迁移前
（§2.5 第一条判据逐代码成立）。512100 / 518800 从「完全没有 qfq」变成
2,437 / 3,235 行，起点等于原 none 起点。

> 回补当时 13 只的 qfq 末日都被写成了 **2026-11-18**（当天盘中）。这是 §2.7 的
> #26 缺陷，已修代码并删掉这 13 行；下表与最终验收都以清理后的状态为准。

**第二步：迁移 023（已应用到生产库）**

| 项 | 迁移前 | 迁移后 |
| --- | --- | --- |
| `daily_bars` 总行数 | 17,251,511 | 17,213,381（**−38,130**） |
| `adjust='none'` 总行数 | 45,593 | 7,463 |
| ETF 侧 none 行数（16 个 ETF 代码全查） | 38,130 | **0** |
| ETF 侧 qfq 行数（迁移只删 none，不动 qfq） | 38,613 | 38,613（**不变**） |
| `daily_bars_none_archive` | 表不存在 | **38,130 行**（整行台账） |
| `sync_state_none_archive` | 表不存在 | **2 行** |
| `sync_state` 键数 | 10,538 | 10,536 |
| 未被 qfq 覆盖而允许删的行 | — | **0**（删除条件全部命中覆盖） |
| `schema_version` | 001…022 | 001…**023**…025 |

被删的两个同步键：`510300 / etf_daily / none`、`510500 / etf_daily / none`。

**非目标数据未被触碰**（逐位校验和，迁移前后完全相同）：
剩余 7,463 行 none 属 **2 个非 ETF 代码**，`sum(close)=34817604.108800`、
`sum(volume)=79707607093903.00`、`sum(amount)=1214571598374287.30`。
这 2 个代码已查明是 **000300 沪深300（2,152 行）与 000905 中证500（5,311 行）**，
`instruments.asset_type='index'`——按 `config.adjust_for_asset` 指数**就该**用
`none`（指数不复权，M-12），属正确存量，不是本轮要清的双键。

**回滚演练（隔离库 `ashare_fund_drill023`，16/16 全过，exit 0）**

用合成数据覆盖删除条件的**每一条分支**，而不是只测「删对了」：
先应用除 023 外的 24 个迁移（含 022/025），再灌 14 行 `daily_bars` + 7 个
`sync_state` 键，然后 023 → 重复 023 → `023_down` → 再 023。

| 分支 | 合成标的 | 断言结果 |
| --- | --- | --- |
| ETF none 被同日 qfq 覆盖 → **删** | E00001 01-02、E00003 两天 | 删除集恰好等于这 3 行 |
| ETF none 独有（qfq 无此日）→ **留** | E00001 01-03 | 保留 |
| ETF 只有 none、一行 qfq 都没有 → **全留** | E00002 | 保留 |
| **指数** none（即使有同日 qfq）→ **留** | I00001 | 保留 |
| **股票** none → **留** | S00001 | 保留 |
| 代码不在 `instruments` → **保守留** | E00004（故意不登记） | 保留 |
| `etf_daily/none` 键：该代码 none 行全删 → **删键** | E00003 | 删除集恰好 1 键 |
| `etf_daily/none` 键：仍有 none 行 → **留键** | E00001 / E00002 | 保留 |
| `etf_daily/qfq` 键、`index_daily` / `stock_daily` 键 → **一律不动** | E00001/E00003/I00001/S00001 | 保留 |

另外 7 项：没有新增/改动的行、**qfq 行一行未动**、归档行数 == 删除行数（3）、
水位归档行数 == 删除键数（1）、归档键与被删键一致、**第二次执行删 0 行**（幂等）、
回滚后 `daily_bars` 与 `sync_state` **逐列还原**（含 `source` / `updated_at` /
`retry_count` / `last_error`，不是只比行数）、两张归档表已删除、
**回滚后再跑 023 结果与首次完全一致**（可重复迁移）。
演练结束隔离库已 DROP，不碰业务库与集成测试库。

**第三步：真链路验收 26/26 全绿**

- 13 只 ETF 的 `/api/market/klines`：口径 `qfq`、`mode=bar`、1,200 根、
  蜡烛与日期逐根对齐、末日 ≤ 2026-11-17（无盘中行）；
- 510300 最新成交量 **2,007,850,600 份**——§1 的手→股换算在真链路生效；
- `/api/freshness` 执行层 `level=ok`、`latest=2026-11-16`；
- **回放窗口刻意选在回补前只有 none 的区间**（2014-01-01 ~ 2017-12-29，
  账户 B-inv-vol，标的 511010 / 511260 / 510050）：可结算交易日
  511010 **977**、510050 **977**、511260 **87**，与 `daily_bars_none_archive`
  台账逐代码相等且首末日期一致（511260 于 2017-08-24 上市，87 天是正确值，
  不是数据缺失）。区间共 1,329 个交易日，931/1,328 天权益变动，
  20,000.00 → 26,246.03，43 天有委托，期末持仓 510050 4,800 份按市价估值；
- **只读证明**：回放前后 `sim_trade` 495 / `sim_equity` 6,660 / `sim_position` 2 /
  `sim_advice_order` 9 / `daily_bars` 17,213,389 一行未变。

**最终行数恒等式**（每一行都有出处，14/14 项对账通过）：

```
17,235,361（回补前）
+    16,150（全历史 qfq 回补净增）
= 17,251,511
−    38,130（迁移 023 删除被覆盖的 none 行，整行归档）
= 17,213,381
+        21（601919 中远海控 2026-10-20~11-17 的正常增量同步，baostock/qfq）
−        13（#26 清理：13 只 ETF 各 1 行 2026-11-18 盘中快照）
= 17,213,389（当前）
```

21 行新增逐日核对交易日历**无缺无重**、全部 ≤ 已确认日 11-17、全部 qfq
（未复活 none 双键）、价格跳变在合理区间、`sync_state` 水位推进到 11-17。

**残留（如实披露，均不影响读路径）**

1. 512100 / 518800 有 qfq 日线但 `sync_state` 无对应水位键：ETF 补数链路
   不写 `sync_state`。K 线与模拟仓回放都已实测正常，日常同步走
   universe/watchlist，不依赖这两个键。
2. 000905 除 5,311 行 none 外还有 **492 行 qfq**（历史遗留）。指数读路径由
   `adjust_for_asset` 强制 `none`，这 492 行取不到、属冗余存储；清理它需要
   另立迁移，不在本轮点名范围（§7 只列 ETF 双键），故保留并在此披露。
3. 158000 / 158001 / 158003 的 `instruments.market` 为 NULL（既有问题，
   非本轮引入）。本轮只纠正了 510300 / 510500 的 SZ→SH，见 §2.7。

### 2.7 验收中发现并修掉的三个缺陷

**#26 ETF 补数把盘中实时快照当日线落库（本轮最严重）**

- 现象：回补后 13 只 ETF 的 qfq 末日都是运行当天 2026-11-18，而当天是盘中、
  日 K 尚未确认。东财分支返回的最后一根是**实时快照**，被当成日线写库。
- 影响面：污染当天的温度 / 信号 / 日报 / 计划，以及 universe 的区间收益与
  净值序列——不是「多一行」这么简单，而是让 T 日结论建立在未确认价格上。
- 修法：`app/data/etf_backfill.py` 增纯函数 `drop_unconfirmed_bars(frame, cutoff)`，
  cutoff 取 `app/data/freshness.py:157 expected_trade_date(...)`（**确认日单一真源**，
  与执行层新鲜度闸门同口径），落库前裁掉 > cutoff 的行，并在 `report.notes`
  逐代码披露裁掉了哪几天。
- 验证：`tests/test_etf_confirmed_day.py` **17 个测试** + 5 种证伪模式
  （盘中最后一根、跨周末、节假日、cutoff 当日、空帧）；污染数据已删除并重建；
  最终验收 **23/23** 全绿（#26 自身验收；并入 ETF 全量验收后为 **26/26**，见 §2.6）；
  行数差额 **14/14** 对账通过（见 §2.6 恒等式）。
- 顺带修掉两个相邻既有缺陷：
  1. `_update_universe` 不写 `returns_as_of` → 收益快照日期永远为空，
     页面无法判断收益是哪天的；现已写入。
  2. `app/data/sync.py:1262-1280 _market_of` 缺 ETF 分支 → 510300 / 510500
     被按代码前缀判成 SZ（实际 SH）。现经 `exchange_of` 正确判定，
     `tests/test_sync.py::TestMarketOf` 覆盖。

**#27 行情页把池外标的一律判成 stock**

- 现象：`/api/market/klines` 对不在自选池里的 `?code=` 直接兜底 `stock`。
  实测 518880（黄金ETF华安）被判成 stock → 前端 `priceDigits` 从 ETF 的 3 位
  掉到 2 位（7.897 显示成 7.90），类型徽章也写着 stock。13 只 ETF 里 11 只中招。
- 修法（`app/web/api_pages.py`）：池内以**用户声明**为准；池外调
  `app/analysis/prices.py:165 resolve_asset_type(settings, code)` 查真实类型
  （声明 → 数据位置探测 → instruments → 指数名表）。模块文档同步写明这条口径
  与前端 `priceDigits` 的耦合。
- 同时修前端：`web/src/pages/Market.tsx` 的下拉选项只来自选池，池外 `?code=`
  会让浏览器显示第一项而**与图不符**。现把当前标的补进选项列表首位。
- 验证：`tests/test_market_klines_type.py` **8 个测试**（红基线恰好是 3 个池外用例）；
  相关 171 个测试全绿；页面契约 44/44；19 个代码的真接口探测；
  浏览器实测三条路径（池外 ETF / 池内 ETF / 池内基金）控制台 0 报错。

**#28 模拟仓把「计划天数」当「已推进天数」上报**

- 现象：2026-11-18 12:00:15 开机日志 INFO「模拟仓已推进：4/4 个账户共补 4 个
  交易日」紧跟 WARNING「没有任何账户被推进」，摘要 `状态=已推进、补跑交易日=4、
  期末权益={}`。
- 根因：`plan_catchup` 的 `end=date.today()` 把盘中未确认的当天也算进待补日；
  `_settle_horizon` 正确判定「待补区间内没有任何可结算行情」并拒绝推进，
  于是 `report.reports` 为空。而 `app/scheduler/jobs.py:_advance_simulation`
  用 `sum(p.count)`（**计划**）当已推进天数上报。**引擎行为是对的，报数是错的。**
- 修法：已推进天数只取自 `report.reports` 的 `days`；为 0 时状态改「未推进」、
  单独给出「计划补跑交易日」、透传引擎的真实原因并点名未运行账户，
  不再输出「账户可能未能建立或行情缺失」这种猜测式诊断；
  部分推进时如实报实际天数并注明差额留待下次。
- 验证：`tests/test_scheduler_sim.py::TestSimJobReportsActualDays` **4 个测试**
  （一天未跑 / horizon 截断只结算 2 天 / 超补跑上限 / 账户未建立点名）；
  真链路：12:13:17 重启后日志只剩一条准确 WARNING
  「模拟仓本次未推进：计划补 4 个交易日，实际推进 0 天。原因：待补区间内没有
  任何可结算行情，未做推进；未运行账户：A-trend-guard、B-inv-vol、
  C-dual-momentum、E-advice」，摘要 `状态=未推进、补跑交易日=0、计划补跑交易日=4`。

---

## 3 看门狗「自动重来」死代码

### 3.1 根因（实测读码）

`app/web/jobs.py`：
- `_watchdog`（:484-511）判定卡死后写文案「正在中止并自动重来」，然后
  **`self._stop.set()`**（:510）；
- `_stop` 同时是用户「停止」按钮的标志（`stop()` :330）；
- 主循环 `while not self._stop.is_set()`（:387）→ 看门狗一置位，循环条件直接假，
  且 :430 `if self._stop.is_set(): message = "已停止…"; break` 先命中；
- 因此 :438 `if self._state.message.startswith("看门狗"): continue` **永不可达**，
  文案承诺的「自动重来」从未发生，用户看到的是「已停止」。
- `deepen_stock_history(should_stop=self._stop.is_set)` 也共用同一标志，
  无法区分「用户叫停」与「看门狗中止本轮」。

### 3.2 修法

- 新增 `self._abort = threading.Event()`：**只表示「中止当前这一轮」**；
  `_stop` 语义收窄为「用户要求整体停止」；
- 传给 `deepen_stock_history` 的 `should_stop` 改为
  `lambda: self._stop.is_set() or self._abort.is_set()`；
- 看门狗置 `_abort`（不置 `_stop`），文案改为
  「看门狗：N 分钟无进展，已中止本轮并自动重来（第 k/K 次，已完成的不会重做）」；
- 主循环条件改为 `while not self._stop.is_set()`，轮末判定：
  - `_abort` 置位 → `attempt_restart += 1`；未超上限则 `_abort.clear()` 后
    `continue`（真正重来）；超上限则写诚实文案并退出；
  - `_stop` 置位 → 「已停止，本次共处理 N 只」并 break；
- **有界**：`MAX_WATCHDOG_RESTARTS = 3`（与 `MAX_AUTO_RETRIES` 分开计数，
  避免网络重试与卡死重来互相刷新计数导致无限循环）；
- `start()` 同时 `clear()` 两个事件；`stop()` 只置 `_stop`（并置 `_abort`
  让阻塞中的本轮尽快返回）；
- 删除 :438 的死分支；`_run` docstring 第 3 层保护改写为与实现一致；
- 看门狗线程退出条件同时看 `_stop`，任务结束后自然退出。

### 3.3 验证

单测注入假 `deepen_stock_history`（可控阻塞/返回/抛异常）+ 假时钟：
1. 心跳停滞 → 看门狗置 `_abort` → 主循环**真的再跑一轮**（调用次数 ≥ 2）；
2. 连续卡死 3 次 → 停止并写明「已自动重来 3 次仍卡住」，不再无限重试；
3. 用户点停止 → 只跑完当前批就退出，**不自动重来**，文案是「已停止」；
4. 重来后成功跑完 → 计数归零、`_rebuild_universe` 正常触发；
5. 现网文案与行为一致（不再出现「自动重来」却显示「已停止」）。

---

## 4 SSE 每连接独占线程

### 4.1 根因（两层；第二层是压测测出来的，不是读码读出来的）

**第一层（读码可判）**：`app/web/events.py` `event_stream` 是**同步生成器**，
`app/web/api.py` `api_events` 是**同步 def** 端点 → Starlette 走
`iterate_in_threadpool`，每次 `next()` 借一个 anyio 默认线程池 worker
（`total_tokens = 40`，已核对安装源），而生成器内部 `sleep(1)`
等于**每条连接每秒占住一个 worker 约 1 秒**、最长 `MAX_STREAM_SECONDS = 600`。
本项目 REST 全部是 `def` 端点，**共用同一个池** → 并发 SSE 逼近 40 时整站 REST 排队。

**第二层（改成异步后仍然劣化，实测才发现）**：异步化只解决了「等待占线程」，
没解决「每条连接各自重算同一份快照」。`task_snapshot` 单次约 **2000ms**
（`_fill_progress` 对 1,720 万行 `daily_bars` 做 `GROUP BY b.code` 再 join instruments），
20 条连接 = 20 份同样的重聚合，挤占的是**进程共享的库连接与 CPU**。

对照实验把机制钉死（`D:/tmp/afc_022_probe_pool.py`，交付前删除）：
同样 20 份 `task_snapshot` 聚合放到**独立进程**里跑，服务端 REST P95 只从
215ms 升到 345ms（**1.6×**）；放在**服务进程内**跑则升到 6457ms（**34×**）。
→ 瓶颈不是「线程不够」，是「同一份昂贵快照被重复计算 N 次」。
**只改异步不够**：20 并发档 P95 从基线 190.2ms 劣化到 6456.9ms（33.95×）。

### 4.2 修法（线上契约一字不改）

第一层按原设计改：

- `event_stream` 改 `async def` + `AsyncIterator[str]`；`api_events` 改 `async def`，
  `StreamingResponse` 直接消费异步生成器；
- 阻塞快照读经 `anyio.to_thread.run_sync` **短时** offload：占用从 600 秒降到毫秒级；
- `sleep(1)` → `await anyio.sleep(1)`；注入点 `sleep` 改为可等待调用，
  `clock` 保持可注入（测试用假时钟不变）。

第二层新增**进程内共享快照层**（`_shared_snapshot`）：

- 按**快照名**（data / task / news / tracking / signature）共享，不按 reader 对象——
  每条连接的 lambda 都是新建的，按对象做键等于没共享；
- **单飞**：`anyio.Lock` + 双检，TTL 内并发连接只算一次，其余直接拿同一份结果；
- **按事件循环隔离**：`weakref.WeakKeyDictionary` 以 running loop 为键，
  避免测试/多循环场景跨循环复用锁；
- **失败不缓存**：reader 抛异常时返回默认值并记 debug，不写进缓存（下一条连接会重试）；
- **注入 reader 绕过共享层**：测试要逐次控制返回值，缓存会让第二次拿到旧值。

TTL 取值（每一个都**严格小于**自己的轮询间隔，由
`test_snapshot_ttl_is_below_its_poll_interval` 断言，保证共享不会让推送变迟）：

| 快照 | TTL | 轮询间隔 |
| --- | --- | --- |
| data（行情水位） | 5s | `DATA_POLL` 15s |
| task（补深状态） | 1s | `TASK_WATCH` 2s |
| news（消息面水位） | 5s | `NEWS_POLL` 10s |
| tracking（持仓跟踪） | 15s | `TRACKING_POLL` 60s |
| signature（状态文件指纹） | 1s | 每轮 1s |

**保持不变**：`retry: 3000`、hello/task/data_updated/tracking_updated/
news_updated/ping/close 七种帧、15s 心跳、600s 上限、
hello.freshness 含 `execution`（前端缓存整体覆盖，缺键会让按钮变灰）、
`GeneratorExit` / `CancelledError` 不吞、结束前发 `close`、无消息重放。

**没有加 CapacityLimiter**：§4.3 原设计写的是「若压测显示快照读仍挤占 REST
线程池，再加独立有界 limiter——以实测决定，不预先加」。共享层落地后实测挤占
已消失（60 并发 1.00×），故不加，避免无谓的并发上限。

### 4.3 压测结果（延后项要求的「先压测再定方案」）

同一台机、同一端口 127.0.0.1:8848、同一采样时长 22s/档、同一矩阵
`0 → 1 → 20 → 40 → 60 → 0`（末档验证回落）。REST 探针打
`/api/freshness` 等真实端点；SSE 侧解析**原始帧**统计
`retry` / `hello` / `hello.freshness.execution` / `ping`。
判据：各档 REST P95 ≤ 无 SSE 基线的 **2 倍**、**0 失败**、契约帧齐全。

**REST P95（ms）与相对基线倍数**

| 并发 SSE | 改造前（同步生成器） | 只改异步 | 异步 + 共享快照 |
| --- | --- | --- | --- |
| 0（基线） | 184.7 | 190.2 | 264.4 |
| 1 | 216.6（1.17×） | 228.0（1.20×） | 246.6（**0.93×**） |
| 20 | 3925.1（21.25×） | 6456.9（33.95×） | 245.6（**0.93×**） |
| 40 | 16664.7（90.23×） | 16602.9（87.29×） | 326.6（**1.24×**） |
| 60 | 28640.7（**155.07×**） | 12856.4（67.59×） | 264.4（**1.00×**） |
| 0（回落） | 212.1 | 175.0 | 235.0 |
| 判定 | 20/40/60 档**不通过** | 20/40/60 档**不通过** | **四档全通过** |

三轮**失败数均为 0**（`failures` 列表为空）；基线绝对值三轮不同属机器状态漂移，
故判据用**同轮基线的倍数**而非跨轮绝对值比较。

**同口径的其余指标（60 并发档）**

| 指标 | 改造前 | 只改异步 | 异步 + 共享 |
| --- | --- | --- | --- |
| 22s 内完成的 REST 请求数 | **3** | **3** | **50** |
| 进程线程峰值 | 60 | 62 | **22** |
| 收到 hello 的连接数 | 20 / 60 | 18 / 60 | **60 / 60** |
| hello 含 `execution` | 20 / 60 | 18 / 60 | **60 / 60** |
| 收到 `retry: 3000` | 60 / 60 | 60 / 60 | **60 / 60** |
| 收到 `ping`（15s 心跳） | **0** | **0** | **60 / 60** |
| hello 首帧 P50（20 并发档） | 17,836ms | 17,542ms | **2,980ms** |

「只改异步」在 60 档比改造前略好，但 20 档反而更差——正好印证 §4.1 第二层：
线程不再被睡占，可重聚合的总量没变，并发越高共享资源越紧。
改造前 40/60 档**连心跳都发不出来**（ping 0），因为 worker 全被占住。

### 4.4 验证（单测 + 真浏览器 + 原始帧）

**单测**（`tests/test_web_api.py`，与 `tests/test_scheduler_sim.py` 合计 **88 项全过**）：

- 契约与异步性：`test_sse_frame_is_single_data_line_with_terminator`、
  `test_event_stream_is_async_generator_and_route_is_coroutine`、
  `test_event_stream_holds_no_thread_while_waiting`、
  `test_event_stream_runs_blocking_readers_off_the_event_loop`、
  `test_max_stream_seconds_is_bounded`、`test_events_route_returns_event_stream`；
- 七种帧与条件推送：`test_event_stream_emits_hello_task_data_update_ping_and_close`、
  `test_event_stream_emits_news_updated_when_watermark_changes`、
  `test_event_stream_does_not_spam_unchanged_task` / `_news`、
  `test_event_stream_survives_broken_reader`；
- 共享层专项 6 条：`test_snapshot_ttl_is_below_its_poll_interval`、
  `test_shared_snapshot_computes_once_for_many_connections`（20 条并发流，
  data/task/news/tracking 四个昂贵 reader **各只算 1 次**）、
  `test_shared_snapshot_single_flight_under_concurrency`（冻结时钟 + 事件门，
  20 个并发只触发 1 次计算且结果全等）、`test_shared_snapshot_refreshes_after_ttl`、
  `test_shared_snapshot_does_not_cache_failures`、`test_injected_readers_bypass_shared_cache`。

**真浏览器**（127.0.0.1:8848/app/market，硬刷新忽略缓存）：

- 页面自身的 EventSource 建连成功：网络面板
  `GET /api/events [200] eventsource mimeType=text/event-stream`；
  顶栏状态点 DOM `class="live-dot live"`、文本「**实时**」、
  title「实时更新已连接：同步或抓取新闻后，页面会自动更新」；
- **控制台 0 条消息**（无 error / warning）；
- 页面内用 `fetch` + `ReadableStream` 读**原始 SSE 字节**另开 20 条连接、保持 20s：
  实际送达 **5 条**，5/5 全部 `200` + `text/event-stream; charset=utf-8` +
  首行 `retry: 3000` + `hello.freshness.execution.level = "ok"` + 各收到 1 次 `ping`，
  **首帧 9~10ms**。
  另 15 条在网络面板里是 `[pending]`——**Chrome 每主机 6 条连接上限**所致
  （页面自身 EventSource 占 1 条），请求根本没发出浏览器，**不是服务端限制**；
  服务端侧的 60 并发能力由 §4.3 的原始 socket 压测证明。
- **线程不随连接数增长**：探针前 20 → 探针中 21~22 → 断开后 **21**；
  对照 §4.3 的 60 并发峰值 22（改造前 60）。断开后无空转 worker。

**如实说明两点（不影响结论，但必须写清）**

1. `data_updated` 今天**无法在真库触发**：它只在**全市场行情水位**变化时推送，
   而当前水位已等于已确认日 `2026-11-17`；要再前进就得写 `2026-11-18` 盘中行，
   正是 §2.7 #26 明令禁止的。故该帧的推送判据由
   `test_event_stream_emits_hello_task_data_update_ping_and_close` 断言，
   不用「造一条盘中数据」来换一次浏览器演示。
2. 客户端** abrupt 断开**时，日志出现 1 次
   `ConnectionResetError: [WinError 10054]`，栈顶在 CPython
   `asyncio/proactor_events.py:165 _call_connection_lost`——**Windows Proactor
   传输层清理的已知噪声，不在应用代码里**。改造前的三份服务器日志
   （`afc_web_023/026/027`，共 248+ 次 `/api/events`）均为 0 次，本轮 135 次里 1 次。
   帧交付、线程回落、REST 延迟均未受影响（其后请求继续 200）。
   **没有加全局 loop 异常处理器去吞它**——那会连真实错误一起掩盖，且超出本轮点名范围。

---

## 5 P2 展示与口径五项

### 5.1 净值线错位（`web/src/pages/Market.tsx:42/62-63`）

`points = closes.filter(...)` 压缩掉 null 后，折线用**压缩索引**算 x，
而蜡烛、均线、刻度用**原始索引** → 只要序列里有一个 null（停牌/缺净值），
收盘线整体左移，与蜡烛和日期刻度对不上。

修法：按原始索引遍历，遇 null 断开，缺口后第一个非空点发 `M`
（与 `maPaths` :68-80 同一套写法）。`points` 仍用于 min/max 与「至少 2 点」判断。
验证：构造含 null 的序列，断言路径点数与 x 坐标按原始索引对齐（纯函数抽出后可单测）。

**落地结果（已验证）**：折线改走 `web/src/lib/chart.ts:13 linePath(values, xOf, yOf)`，
按**原始索引**遍历、遇 null 置 `started=false`、缺口后第一个非空点发 `M`；
`points`（filter 后）只用于 min/max 与「至少 2 点」判断，不再参与 x 计算
（`web/src/pages/Market.tsx:43/66`）。

- 纯函数单测 `web/tests/chart.test.ts` **7/7 通过**，含「中间有 null：断开并在缺口后
  重新发 M，x 不左移」「前导 null」「多段缺口」「全 null/空序列返回空串」
  「NaN/Infinity 视为缺口」「digits 精度」。
- 浏览器实测（真服务 8848，`/app/market`）：
  - **净值模式**（fund 110022，n=250）：折线路径 **250 个点 == dates 长度**，
    首点 x=53.7=`xOf(0)`、末点 x=882.3=`xOf(249)`，**逐点最大偏差 0.0000px**；
    首末日期刻度 x 与首末点对齐。
  - **日线模式**（etf 518800，n=250）：MA20/MA60 是**真实含 null 的序列**
    （后端 `_ma_series` 前 19/59 个为 null）。实测 MA20 首点 `M116.9`=`xOf(19)`、
    点数 **231 == 非空值数**；MA60 首点 `M250.0`=`xOf(59)`、点数 **191**；
    两条末点均 882.3=`xOf(249)`。若仍是压缩索引，首点会落在 `xOf(0)`=53.7 —— 
    这就是「不左移」的直接证据。250 根蜡烛实体中心**逐根偏差 0.0000px**。
- **如实披露**：全库 `daily_bars.close IS NULL` 与 `fund_nav.unit_nav IS NULL`
  均为 **0 行**（SQL 实查），所以「序列中段出现 null」这一分支**无法用现网数据触发**，
  该分支由上述确定性单测覆盖；现网可触发的是 MA 的**前导 null**，已实测。
- 同轮附带修掉 #29（成交量柱中心偏移），见 §9。

### 5.2 温度阈值写死（`TrendChart.tsx` / `Overview.tsx`）

后端 `/api/score/detail` 已下发 `thresholds.attack/defend`
（`api_pages.py:604-611`），`Score.tsx:27-28` 已用；但
`TrendChart.tsx` 的均衡区间矩形（:70）、两条阈值虚线（:82-83）、
`<desc>`（:68）、图例（:104/:108）全写死 40/70，
`Overview.tsx:438` 的 card-sub 也写死。改配置后图与文案会说谎。

修法：
- `TrendChart` 增 `thresholds?: { attack: number; defend: number }`，
  矩形/虚线/desc/图例全部由它驱动；未传时回落 70/40（仅作为后端缺数据的兜底）；
- `Score.tsx` 把已有的 attack/defend 传进去；
- `Overview.tsx` 复用 `["score-detail"]` 缓存键取 thresholds（不新增接口调用），
  card-sub 改为动态文案。
验证：tsc + vite build；浏览器把阈值改成非 40/70 后图与文案同步变化（实测）。

**落地结果（已验证，双向）**：`TrendChart.tsx:11/25-26` 增 `thresholds` 入参，
矩形（:77）、两条虚线（:89-90）、`<desc>`（:75）、图例（:111/:115）全部由它驱动；
`Score.tsx` 与 `Overview.tsx:162-163/445/458` 复用 `["score-detail"]` 缓存键取阈值，
未新增接口调用。

实测方式：**只用环境变量覆盖**（`AFC_SCORING__ATTACK_THRESHOLD=62`、
`AFC_SCORING__DEFEND_THRESHOLD=28`）重启服务，`config.yaml` **一字未改**（实测后仍为 70/40）。
取 62/28 而非 65/35，是为了让区间**跨度也变**（30→34），矩形高度才会跟着变，
避免「只平移、看不出差别」的弱证据。

| 观测点 | 70/40（基线） | 62/28（覆盖后） | 判据 |
| --- | --- | --- | --- |
| `/api/score/detail.thresholds` | 70 / 40 | **62 / 28** | 配置→接口通 |
| 均衡矩形 y | 61.20 | **74.32** | `=y(attack)`，12+(1−a/100)×164 |
| 均衡矩形 height | 49.20 | **55.76** | `=y(defend)−y(attack)` |
| 两条阈值虚线 y | 61.20 / 110.40 | **74.32 / 130.08** | 同上 |
| `<desc>` 结尾 | 「40–70 分为均衡区间」 | 「**28–62** 分为均衡区间」 | 读屏等价物同步 |
| 图例 | 「均衡区间 40–70」「40 / 70 阈值」 | 「均衡区间 **28–62**」「**28 / 62** 阈值」 | 同步 |
| Overview card-sub | 「均衡区间 40–70 · 进攻 >70 · 防守 <40」 | 「均衡区间 **28–62** · 进攻 >**62** · 防守 <**28**」 | 同步 |
| Score 建议行 | — | 「进攻 > **62** · 防守 < **28** · 均衡 **28–62**」 | 同步 |

断言数：Score 页 **6/6**、Overview 页 **9/9**（含「全页无旧阈值文案 40/70」扫描，命中 0 行）。
恢复默认配置重启后，矩形回到 y=61.20 / h=49.20、图例回到「40–70」「40 / 70 阈值」——
**双向跟随**，排除「写死」与「只读一次缓存」两种可能。两页 console **0 条消息**。

### 5.3 调仓日 cap 短暂突破（`app/strategies/trend_guard.py:366-394`）

`_apply_held_cap` 只统计 `c in account.positions` 的目标权重；
调仓日**新入选标的不在持仓里** → 不计入 cap 总额 →
当日总敞口可达 `cap + budget`（最坏 2×cap），次日才被压回，白白多一次换手。

修法：cap 作用于**全部正目标权重**（新入选 + 继续持有），按比例缩减并改写理由
（理由文案沿用现有「风控压仓」写法，把「持仓总权重」改为「目标总权重」以如实描述）。
非调仓日路径（:194）行为不变（那时目标本来就全是持仓）。
验证：单测构造「持仓 60% + 新入选 40%、cap 70%」→ 断言总目标 ≤ 70%、
理由写明压仓、且新标的也被缩；回归既有 trend_guard 测试与模拟仓台账。

**落地结果（已验证）**：`_apply_held_cap` 改名 `_apply_target_cap`
（`app/strategies/trend_guard.py:366`），统计口径从「持仓内的目标权重」改为
**全部正目标权重**，三处调用点（:194 非调仓日、:254、:315 调仓日）统一走它；
理由文案 :396 改为「风控压仓：**目标总权重** … 超过当前上限 …」，并保留原策略判断。

- `tests/test_strategies.py:431 test_cap_scales_new_picks_and_holdings_together`：
  持仓 60% + 新入选 40%、cap 70% → 总目标 ≤70%、HELD=**0.42**、NEW=**0.28**
  （新标的确实被缩）、NEW 理由含「风控压仓」且保留「原策略判断：趋势确认入选」。
- 同文件另有「总额未超 cap 不缩」等回归用例；三文件合计
  （`test_strategies.py` + `test_plan_tracking.py` + `test_market_score_factors.py`）
  **123 passed**，全量 **1749 passed**。
- 非调仓日路径行为不变（那时目标本来就全是持仓，口径等价）。

### 5.4 亏损平仓标「已止盈」（`app/analysis/plan_tracking.py:1029`）

真实成交配对路径里，只要 `sell_shares >= buy_shares` 就无条件
`outcome_label = "taken_profit"`，亏钱平仓也显示「已止盈」。
行情回放路径（:464）的 taken_profit 是**按触发价判定的**，机制已知，保留不动。

修法：真实成交配对**不声称无法验证的机制**。新增结局值
`closed_actual`（标签「已平仓（真实成交）」），备注写明
「按真实买卖配对结算，盈亏见收益率；未判定了结机制（止损/止盈/手动）」。
- `Outcome` Literal、`by_outcome` 标签表、`app/cli.py:2157` 的符号映射、
  `app/models.py:694` 注释同步；
- 胜率/盈亏因子/平均收益**不受影响**（它们按 `return_pct` 符号算，:183/:202）；
- `docs/TRADING_STANDARDS.md` §10 结局表补一行，并写明
  「真实成交配对不推断止盈/止损机制」；
- 既有测试断言的 taken_profit 全部来自回放路径，实测不受影响。

**落地结果（已验证）**：真实成交配对路径 `app/analysis/plan_tracking.py:1035`
一律记 `closed_actual`，不再声称无法验证的了结机制。同步落点：
`Outcome` Literal（:60）、`by_outcome` 标签表（:279，中文「已平仓（真实成交，未判定了结机制）」）、
`app/cli.py:2157-2163` 符号映射（空心圆 ○，与止盈/止损的实心符号区分）、
`app/models.py:759` 注释、`docs/TRADING_STANDARDS.md:439/479` 结局表与口径说明。
新增迁移 **024_plan_outcome_closed_actual.sql**：**只改列注释、不动任何数据**
（`closed_actual` 长 13，现有 `VARCHAR(16)` 容得下，无需改类型或约束）。

- `tests/test_plan_tracking.py:609` 起 4 个用例：**盈利**平仓也是 `closed_actual`
  （不是 taken_profit）、亏损平仓同样、`by_outcome() == {"closed_actual": 2}`、
  备注写明未判定机制。
- 胜率/盈亏因子/平均收益**不受影响**：它们按 `return_pct` 符号计算，与结局标签无关。
- 行情回放路径（:464）的 taken_profit 按触发价判定，机制已知，**保留不动**。

### 5.5 10 个月窗口标「近 3 年」（`app/analysis/market_score.py:322-357`）

`window = frame.tail(750)` 注释「约 3 年」，但门槛只有 `len(window) >= 200`
（≈10 个月）即可通过，note 与 raw 键仍写「近 3 年 / 3年最低 / 3年最高」。

修法：**只改披露，不改评分**（评分逻辑与分位算法一字不动）：
- note 写实际窗口：`主要指数点位近 {n} 个交易日（约 {n/244:.1f} 年）平均分位 …`；
- 窗口 < 750 时追加「不足 3 年，分位代表性有限」；
- raw 键改为 `{code}_窗口最低` / `{code}_窗口最高` / `{code}_窗口天数`；
- 因子被排除时的文案「指数历史不足 3 年」改为按实际门槛描述（≥250 根才参与）。
验证：单测断言 note/raw 键随窗口长度变化、**score 与修复前逐位一致**；
重跑 `afc score` 对比总分不变。

**落地结果（已验证，评分一字未动）**：新增纯函数
`app/analysis/market_score.py:330 valuation_window_text(lengths)`，
把**实际**窗口写成「N 个交易日（约 Y 年）」，多指数长度不同时给区间；
门槛常量显式化：`VALUATION_MIN_BARS=250`（:61）、`VALUATION_MIN_WINDOW=200`（:59）；
raw 键改为 `{code}_窗口天数 / _窗口最低 / _窗口最高`（:368-369）；
被排除时文案按真实门槛描述（:377「指数历史不足（需 ≥250 根日线…」）。

- 单测（`tests/test_market_score_factors.py`）：
  `:366` 窗口文案（750→「约 3.1 年」、244→「约 1.0 年」、[200,750]→区间）、
  `:373` 短窗口披露（300 根→note 含「300 个交易日」「约 1.2 年」「代表性有限」，
  且**不含**「近 3 年」）、`:387` 满窗口**不加**代表性告警、
  `:394` **score 逐位等于文档化分位映射**（7 个分位点，abs=1e-9）、
  `:406` 历史不足时文案给出真实门槛数字、`:413` 窗口低于下限退出加权。
- **真链路零写入复核**：`compute_market_score(settings, persist=False)`
  重算 2026-11-17 → 总分 **20.7977**、建议**防守**；库内最新行
  `(2026-11-17, Decimal('20.7977'), '防守')` → **逐位一致 True**。
  用 `persist=False` 而非 `afc score`，避免为验证而覆写生产评分行。
- 现网 raw 实测：`000300_窗口天数=750`、`000300_窗口最低=3159.25`、
  `000300_窗口最高=5059.66`；`000905_窗口天数=750`、最低 4450.96、最高 9031.38；
  平均分位 0.551 → 估值因子 46.15。**已无任何「3年最低/3年最高」键**。
  本机窗口恰为满 750，故 note 如实写「近 750 个交易日（约 3.1 年）」；
  短窗口分支由上述单测覆盖。

---

## 6 efinance 两条附带缺陷（实测）

1. **ETF 不复权链路产出空 bar**：`ef.fund.get_quote_history("510300")` 返回的是
   **基金净值帧**（列 `['日期','单位净值','累计净值','涨跌幅']`，3,533 行），
   `normalize_frame` 因 `unit_nav` 非空而保留行，`frame_to_bars` 于是产出
   **3,533 条 `close=None / volume=None / amount=None`** 的 bar。
   修法：该路径显式要求帧里有 `close` 列且非空，否则 `NoDataError`
   （让注册表降级到其它源），绝不产出无价格的 bar。
2. **指数链路取不到数据 / 取错数据**：`em_secid("000300")` → `0.000300`，
   实测 `0.000300` 与 `1.000300` **都返回空**并打印「证券代码可能有误」。
   改用**裸 6 位代码**再测（2026-11-13~11-17，与 `ak.index_zh_a_hist` 同日对拍）：

   | 代码 | efinance 返回名称 | efinance 收盘 | akshare 指数收盘 | 判定 |
   | --- | --- | --- | --- | --- |
   | 000300 | 沪深300 | 3976.46 | 3976.46 | 一致 |
   | 399006 | 创业板指 | 2292.20 | 2292.20 | 一致 |
   | 000905 | **厦门港务（个股）** | **7.79** | **6283.01** | **静默取错标的** |

   `ef.stock.get_quote_history` 只按证券代码查，**无法区分指数与个股**：
   000905 既是中证 500 指数又是厦门港务，返回的是个股行情。
   这比「取不到」更危险——会把个股价格当成指数点位写进库。
   **落地决定：把 `index` 从 `EfinanceSource.supports()` 去掉**，
   注册表直接跳过（指数由 akshare 东财/新浪与 baostock 提供，实测均已覆盖）；
   同时删除只为指数服务的 `em_secid`（全仓 grep 确认无其它调用方）
   与 `tests/test_sources_fallback.py::test_em_secid`。
   存量影响：实测 `daily_bars` 中 akshare/efinance 的行**没有一条是指数**
   （akshare：etf 1 码 2,129 行 / fund 38 码 186,971 行 / stock 223 码 732,690 行；
   efinance：stock 1 码 492 行），指数行全部来自 baostock，故本改动不动存量。

---

## 7 验证矩阵（交付前必须全绿）

全部于 2026-11-18 在**最后一处代码改动之后**重跑，结果如下（非计划、是实测）：

| 项 | 命令/手段 | 判据 | 实测结果 |
| --- | --- | --- | --- |
| 单元/集成 | `RUN_DB_TESTS=1 python -X utf8 -m pytest` | 0 failed，新增测试覆盖本轮每项 | **1749 passed，0 failed，exit 0**（55.60s），日志 0 条 FAILED/ERROR |
| 静态 | `ruff check app tests scripts` | 0 error | **All checks passed!** |
| 前端 | `npm run build`（`tsc -b && vite build`）+ `npm test` | 0 error | build **exit 0**（1.89s）；node --test **7 pass / 0 fail** |
| schema | `python scripts/check_schema.py` | 表数一致（含归档表） | **33 张表**与 `app/models.py` 完全一致，迁移 **001–025** 全应用 |
| 页面契约 | `python scripts/verify_pages_contract.py` | 44/44 | **合计 44 项，失败 0 项** |
| 接口 | `python scripts/audit_api.py --base http://127.0.0.1:8848` | 0 error / 0 slow | **53 个 GET，失败 0、慢于 5s 的 0**，最慢 2.76s（`/api/backtest`）；两个 400 是缺必填参数的**正确中文校验**（`/api/sim/position`、`/api/funds/profiles`） |
| 迁移 022/025 | 隔离库 `ashare_fund_drill022`，各自单跑 + 顺序合跑再逐个回滚 | 行数与内容逐行还原 | **24 项全通过**（§1.4），跑完即删库 |
| 迁移 023 | 隔离库 `ashare_fund_drill023`，9 条判据分支 + 7 项附加断言 | 只删被 qfq 覆盖的 none；逐列还原 | **16/16 全过，exit 0**（§2.6），含 `source/updated_at/retry_count/last_error` 逐列还原、二次迁移删 0 行、两张归档表删净、重迁移结果一致；跑完即删库 |
| 单位判据 | 真源对拍 21 个手组 + 7 个混合嫌疑组 + 2 个边界组 | 手组归一后 ratio=1；嫌疑/边界组恒为 1（不动） | 见 §1.2–§1.4：62,029 行 ×100，5,380 组 Decimal 精确对账全覆盖 |
| NaN | `volume='NaN'::numeric` 等 7 列计数 | 迁移后 0 行；写库边界单测在旧行为下失败 | 迁移前 9,027 行含 NaN → 迁移后 **0 行**（§1.5、§2.5） |
| 真链路·净值线 | 浏览器 `/app/market`（fund 110022 / etf 518800） | 折线与蜡烛、刻度按原始索引对齐 | 净值线 250 点 == dates，**逐点偏差 0.0000px**；MA20/MA60 真实前导 null 下首点 `xOf(19)`/`xOf(59)`、点数 231/191；250 根蜡烛 + 250 根量柱中心偏差均 **0.0000px**（§5.1、§9 #29） |
| 真链路·阈值 | 环境变量覆盖 62/28 重启 → 实测 → 恢复 70/40 重启 | 图与文案双向跟随配置 | Score **6/6**、Overview **9/9**；矩形 y 61.20→74.32→61.20、h 49.20→55.76→49.20，desc/图例/card-sub/建议行全跟随，全页旧阈值文案命中 **0**（§5.2） |
| 真链路·SSE | 浏览器 EventSource + 顶栏状态点 | 实时连接、契约齐全 | `.live-dot live`「实时」，`[200] eventsource`，首帧 9–10ms，hello 含 `execution`，console **0 条**（§4.4） |
| 真链路·ETF K 线 | 池内 510300 + 池外无水位 518800 | 类型/精度/徽章/下拉一致 | `type=etf`、`adjust=qfq`、`mode=bar`、徽章 etf、价格 3 位小数（8.282）、`<select>` 文本与图表同一标的、lastDate 2026-11-17（§9 #27） |
| 评分不变 | `compute_market_score(persist=False)` 对比库内行 | 总分逐位一致 | 2026-11-17 重算 **20.7977 / 防守** == 库内 `Decimal('20.7977') / 防守`，**零写入**（§5.5） |
| 压测 | 60 并发 SSE + REST 延迟，三组同机同端口同 22s | 见 §4.3 判据 | REST P95 相对基线 **0.93/0.93/1.24/1.00×**（改造前 1.17/21.25/90.23/155.07×）；60 并发下 REST 完成 3→3→**50**、线程峰值 60→62→**22**、hello 20→18→**60**/60、ping 0→0→**60**/60（§4.3） |

**测试隔离缺陷（本轮查出并修掉）**：首次开 `RUN_DB_TESTS=1` 跑全量出现
`1 failed, 1748 passed`（`test_tier_b.py::test_generate_signals_includes_fund`
报 `DatabaseUnavailable`）。根因**不是产品代码**：
`tests/test_config_cli.py::test_db_failure_message_is_actionable` 用
`CliRunner` 跑 `doctor --config <tmp>`，而 CLI 会把 `--config` 写进**进程级**
`AFC_CONFIG_FILE`（`app/cli.py:61/147`，产品行为）；该测试没登记原值，
于是 port=1 的临时配置留给后续所有 `load_settings()`。
`test_idempotent.py` 在 `RUN_DB_TESTS=1` 下的全局 `dispose()` 清空引擎缓存后，
`app/analysis/market_score.py:165 _latest_trade_date` 重新 `load_settings()`
就踩到这份污染配置。上一轮全量绿是因为**没开**这个开关。
修法：invoke 前 `monkeypatch.setenv("AFC_CONFIG_FILE", str(config))` 登记原值，
teardown 自动还原。两文件复现 **70/70 绿**，全量重跑 **1749/1749 绿**。

## 8 边界（本轮不做）

- 不接券商、不自动下单；不改评分权重、不改风控阈值默认值；
- 不启用 Tier C（PE/PB/ROE）——需用户拍板；
- 不动 `daily_bars` 里 baostock 的 16,267,486 行的**成交量单位**（实测已是股/份）；
  例外见 §1.5：其中 9,027 行的 `volume/amount` 是 numeric NaN，
  本轮把它改成 NULL（数据表示修正，行为影响实测为零，逐行可回滚）；
- 不删任何未被 qfq 覆盖的 none 历史；
- 不新增数据源、不新增因子。

---

## 9 收尾新发现与如实披露

### 9.1 #29 行情图成交量柱中心偏离蜡烛轴（验收 §5.1 时顺带查出）

- **现象**：`web/src/pages/Market.tsx` 成交量柱的左偏移写
  `xOf(index) - Math.min(3, slot / 2)`，宽度却写 `Math.max(1, Math.min(6, slot * 0.7))`。
  两个表达式在 `slot < 6`（即 n > 约 139 根）时**不相等**：
  半宽应是 `min(3, slot*0.35)`，而偏移用了 `slot*0.5` →
  整排柱子比蜡烛/刻度轴**左偏 `slot*0.15`**。n=250 实测偏移 **0.4992px**。
- **为什么算缺陷**：蜡烛实体用 `xOf(index) - bodyWidth/2`（中心精确落在 `xOf(index)`），
  日期刻度也用 `xOf(index)`；只有量柱自成一套，量价对照时柱心与蜡烛心不在同一竖线上。
  属亚像素级、不报错、只在做「同一天的量与价对齐」判读时才显形。
- **修法**：提出 `const volWidth = Math.max(1, Math.min(6, slot * 0.7))`，
  偏移改 `xOf(index) - volWidth / 2`、宽度直接用 `volWidth`（单一真源，与蜡烛同一套写法）。
- **验证（浏览器实测，真服务 8848，etf 518800 / n=250）**：
  价格区矩形 **250** 个、成交量区矩形 **250** 个；
  蜡烛中心逐根最大偏差 **0.0000px**、量柱中心逐根最大偏差 **0.0000px**；
  量柱宽度实测 **2.3296** == `min(6, slot*0.7)` 期望值。
  修复前同一探针实测**首根量柱**中心 53.165、期望 `xOf(0)`=53.664 → 偏 **0.499px**
  （理论值 `slot*0.15` = 3.328×0.15 = 0.4992）；修复后逐根最大偏差 0.0000px。
  修复前只测了首根，未测全量最大值，故此处不声称「修复前最大偏差」。
- **探针自证伪记录**：第一版探针用「宽度<3」区分蜡烛与量柱，误把 500 个矩形
  全当蜡烛（两者宽度都是 `slot*0.66/0.7` 量级）→ 报「蜡烛数 500≠250」。
  改用**价格区/成交量区 y 分界**（`PAD.t+plotH=182`）后才是正确分类。
  这条记下来是为了说明：报「有问题」之前先证伪自己的判据。

### 9.2 如实披露（未验证 / 无法验证 / 既有残留）

1. **`data_updated` 今日无法真触发**：该事件只在全局 `latest_trade_date` 变化时发。
   今天（2026-11-18）是盘中，确认日仍是 11-17，同步不会产生新确认日。
   已验证的是 hello/task/news/tracking/ping/close 与签名门控；
   `data_updated` 的分支由注入式单测覆盖，**没有**为了演示而伪造盘中 bar。
2. **净值线「中段 null」分支无现网数据**：全库 `close IS NULL` / `unit_nav IS NULL`
   均 0 行，故该分支只有确定性单测证据；现网可触发的是 MA 前导 null，已实测（§5.1）。
3. **1× `ConnectionResetError [WinError 10054]`**：压测期间出现 1 次，栈帧全在
   CPython `asyncio/proactor_events.py:165 _call_connection_lost`，无应用帧；
   改造前 248+ 请求 0 次、改造后 135 请求 1 次。判定为 Windows Proactor
   在客户端 abrupt reset 时的既有噪声，**未加**全局 loop 异常处理器去掩盖它。
4. **关机时的 `CancelledError` traceback 是既有行为，不是本轮回归**：
   优雅关机超时（`timeout_graceful_shutdown=3`）会取消仍在推流的 SSE 连接，
   uvicorn 打印 `Cancel N running task(s), timeout graceful shutdown exceeded`
   与 `Exception in ASGI application`，栈帧全在
   `starlette/responses.py:232 listen_for_disconnect` → `uvicorn/httptools_impl.py:563`
   → `asyncio/locks.py:212`，**无一行应用代码**。
   证伪依据：`logs/server.log`（最后写入 2026-11-17 00:33，迁移只到 010，
   远早于本轮 SSE 改造）里同一痕迹已有 **26 次**。
5. **既有残留（非本轮引入，均不影响读路径）**：512100/518800 有 qfq 日线但
   `sync_state` 无水位键；000905 有 492 行取不到的 qfq 冗余；
   158000/158001/158003 的 `instruments.market` 为 NULL；
   排名层陈旧提示「已过期 2026-10-19」是数据水位问题（需 `afc sync`），不是显示缺陷。
6. **本轮明确没做**：开 `persist` 的 ETF 全量回补重跑（避免为验证而改生产数据）；
   全局 asyncio 异常处理器；Tier C（PE/PB/ROE）——需用户拍板。
7. **一条被自己证伪的猜测（记下来防止再犯）**：收尾时曾以为「信号/日报产物
   停在比行情更早的日期」。实查 `max(trade_date)`：`daily_bars`、`signals`、
   `daily_reports`、`market_score` **全部 = 2026-11-17**，`trade_plan.plan_date`
   与 `action_plan.plan_date` 也都是 2026-11-17 —— **不存在缺口**。
   误判来源是把接口巡检里探测用的 `/api/reports/2026-11-16` 当成了「最新日报只到 11-16」。
   该猜测已撤回，不写进结论。

---

## 10 #30 持仓估值的价格源被同代码基金净值覆盖（收尾新发现，同轮修复）

`docs/flow-audit-2026-11-17.md` 的 M-14 早就记过「资产类型代码重码 2,715 个」，
但当时只落到**选股入池**层面。收尾复核读路径时发现同一根因在**持仓估值**上还有一条
未修的分支，且它直接影响金额，不是展示问题。编号接本轮，记为 **#30**。

### 10.1 真库实测（可复现，非构造数据）

`daily_bars` 与 `fund_nav` 的代码交集 = **2 个**：`000411`、`000960`。
`instruments` 里这两个代码各有两行（`stock` 与 `fund` 两种身份）：

| 代码 | 股票身份 | 基金身份 | 日线末日 / 收盘 | 净值末日 / 单位净值 |
| --- | --- | --- | --- | --- |
| 000411 | （重码） | 景顺长城优质成长股票A | 2026-10-21 / 9.69 | 2026-11-16 / 2.579 |
| 000960 | 锡业股份 | 招商医药健康产业股票 | 2026-10-16 / **25.65** | 2026-10-16 / **2.479** |

直接调 `latest_prices(settings, ["000960"])`（只读，不写库）：

```
{'000960': {'price': 2.479, 'price_date': 2026-10-16, 'source': 'akshare'},
 '000411': {'price': 9.69,  'price_date': 2026-10-21, 'source': 'baostock'}}
```

三处与事实不符：

1. **锡业股份（股票）被按基金净值 2.479 估值**，而不是日线收盘 25.65
   → 市值低估 **90.33%**，浮动盈亏完全失真；
2. `adjust_position(code="000960", kind="stock", market_value=…)` 用这个价折算份额
   （`portfolio.py:802` `target_shares = mv / px`）→ 份额多算 **25.65 / 2.479 = 10.35 倍**。
   这一条**改的是持仓数量**，不是显示；
3. **返回了没请求的代码**：只要 `["000960"]`，却多出一个 `000411` 键；
   请求 `["600000"]` 同样多出 `000411`。而且这个泄漏键的口径还是错的——
   `000411` 在自选基金池里，单独请求时正确返回净值 **2.579**，
   作为泄漏键出现时却返回股票日线 **9.69**：**同一函数、同一代码、两种口径**。

当前持仓只有 `008163` / `110020` 两只场外基金，所以**今天的账面数字没有被污染**；
缺陷在用户录入任一重码股票（或把自选基金记成股票持仓）的那一刻生效。

### 10.2 根因（读码，三处叠加）

| 位置 | 实现 | 问题 |
| --- | --- | --- |
| `portfolio.py:179-180` | `fund_codes = set(settings.watchlist.funds)`；`bar_codes = code_list - fund_codes` | 分类依据是**自选池成员资格**，不是这条持仓自己的 `asset_type` |
| `portfolio.py:203` | `nav_codes = code_list` | 净值查询覆盖**全部**请求代码，含股票 / ETF / 指数 |
| `portfolio.py:213-220` | NAV 结果直接 `result[code] = …` | 写在日线之后**无条件覆盖**，重码股票的收盘价被净值顶掉 |
| `portfolio.py:223` | `missing = [c for c in fund_codes if c not in result]` | 兜底遍历**整个自选基金池**而非请求集合 → 返回未请求的代码 |

### 10.3 口径（先定口径，再改代码）

> **价格源由「这条持仓自己的 `asset_type`」决定，不由自选池成员资格决定。**

| `asset_type` | 首选 | 兜底 |
| --- | --- | --- |
| `fund`（场外基金） | `fund_nav.unit_nav` 最新一行 | `daily_bars.close` 最新一行（净值缺失时，`source` 如实标日线来源） |
| `stock` / `etf` / `index` | `daily_bars.close` 最新一行 | **无**——取不到就是取不到，由 `position_views` 按成本价估值并标「成本价（未取到行情）」 |

配套约束：

1. 净值查询只覆盖**请求集合内**被判为 `fund` 的代码，且**不得覆盖**场内标的已取到的结果；
2. 兜底查询同样只在请求集合内；**返回键集合 ⊆ 请求键集合**（规范化后）；
3. 调用方未传 `asset_type` 时沿用自选基金池判定（保持既有行为，不制造新的隐式口径）；
4. **不改** `PositionView.price_source` 的文案（「现价」/「成本价（未取到行情）」）——
   审查项 K 的前端契约（`priced` / `costValued` 双集合）依赖它，改文案等于改契约；
5. 展示价与申赎锚点仍用 `unit_nav`，**不动**审查项 G 已定的「收益/波动/峰值/回撤用 `acc`」口径。

### 10.4 落点

* `app/analysis/portfolio.py::latest_prices` 增 keyword-only 参数
  `asset_types: Mapping[str, str] | None = None`，按上表分流；
* `position_views`（`:268`）传 `{row["code"]: row["asset_type"]}`（持仓行自己的类型，权威）；
* `adjust_position`（`:789`）传 `{code: kind}`（该函数本来就按 `kind` 定位持仓行）；
* 新增 `tests/test_portfolio_price_source.py`：离线 monkeypatch `read_df`，
  同时断言**取到的值**、**被查询的代码集合**、**返回键集合**三件事。

### 10.5 验收

* 红 → 绿：修复前「重码股票按净值估值」与「返回未请求代码」两条必失败；
* 真库复跑同一探针：`000960` → 25.65 / 2026-10-16 / 日线来源，返回键只有 `000960`；
  `000411` 单独请求仍为净值 2.579（自选基金口径不变）；
* 真库 `position_views()`：两只基金持仓的市值 / 盈亏 / 权重与修复前**逐位相同**；
* 全量 pytest（`RUN_DB_TESTS=1`）+ ruff 全过。