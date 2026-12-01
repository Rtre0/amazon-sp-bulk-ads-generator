# 财务核算与利润统计 · 设计说明

> 版本：v1.2 · 2026-12-01
> 状态：**Step 1 / Step 2 / Step 3 全部完成**（表结构、抓取服务、接口、前端页面、69 项测试）。
> 线上已可用，见 CHANGELOG v2.17.0。

---

## 1. 数据源调研结论

需求文档里「数据来源」一栏是空的，我先把它查清楚了。

### 1.1 结论：走赛狐「财务 → 结算中心」

赛狐有一个独立的财务子应用（`/finance/web/transition.html`），里面「结算中心」的
数据来自亚马逊结算报告（Settlement Report），字段已经包含我们要的全部内容。

已定位到的接口族（**实测可用，code=0 有数据**）：

网关：`https://www.sellfox.com/api/gw/sellfox/sellfox-fin-amazon/sellfox/`

| 用途 | 接口 | 关键字段 |
| --- | --- | --- |
| 结算看板（顶部卡片） | `settlement/getSettlementBoard` | `totalSettlement` / `finishSettlement` / `unfinishedSettlement` |
| **结算汇总（主数据源）** | `settlementSummary/selectGroupPage` | 见下表 |
| 汇总合计 | `settlementSummary/selectGroupPageSum` | 同上 |
| **结算明细（逐笔）** | `settlementDetail/selectSettlementDetailPage` | `orderId` / `transactionType` / `amountType` / `amount` |
| 打款列表 | `settlement/selectSettlementTransferPage` | `transferAmount` / `accountIncome` |

`selectGroupPage` 一行 = 一个店铺的一个结算周期，字段正好对上亚马逊后台：

| 赛狐字段 | 亚马逊后台对应 | 说明 |
| --- | --- | --- |
| `accountIncome` | 销售额 | 账户收入 |
| `accountRefund` | 退款 | 负数 |
| `accountExpenditure` | 支出 | 负数（佣金 + 广告 + 杂费） |
| `accountNetIncome` | **净收入** | 本周期净额 |
| `beginningBalance` | 期初余额 | |
| `transferAmount` / `arrivalAmount` | 转账金额 | |
| `settlementId` | Settlement ID | |
| `groupStartStr` / `groupEndStr` | 结算周期 | `2026/11/03 15:09:58` |
| `processingStatusStr` | 已结算 / 未结算 | |
| `fundTransferStatusStr` | 转账成功 | |
| `accountTypeStr` | 标准订单 | |
| `storeName` / `currency` / `marketplaceName` | 店铺 / 币种 / 站点 | |

`selectSettlementDetailPage` 一行 = 一笔费用，**带 `orderId`**，所以能反查卖货日期：

| 字段 | 例子 |
| --- | --- |
| `orderId` | `250-1901559-3657433` |
| `transactionType` | `Order` / `Refund` / `ServiceFee` |
| `amountType` + `amountDescription` | `ItemPrice/Principal`、`ItemPrice/Tax`、`ItemFees/Commission`、`Points/PointsGranted`、`ServiceFee/Cost of Advertising` |
| `amount` | `-359.0` |
| `postedDateTimeStr` | `2026-11-26 05:02:39`（结算时间，**不是**下单时间） |
| `msku` / `quantityPurchased` | |

请求体（实测通过，缺一个字段就 `code=-1`）：

```json
{"shopIds": [], "marketplaceIds": [], "currency": "", "status": "",
 "accountTypes": [], "timeType": "settlementStartTime",
 "startTime": "2026-10-01", "endTime": "2026-12-01",
 "fundTransferStatus": [], "arrivalStatus": [], "processingStatus": "",
 "searchContents": [], "searchType": "settlementIds", "searchMode": "exact",
 "negative": false, "orderBy": null, "desc": true,
 "pageNo": 1, "pageSize": 20, "isSite": false}
```

> 之前扒到的 `settlementSummary/selectGroupPage.json`（无 `.json` 后缀那批）是**旧版接口**，
> 参数校验直接报错，别用。

**为什么不用别的源：**

- **SP-API Finances**：16 家店里只有 2 家做过 SP-API 业务报告授权，覆盖不了。
- **店铺日报**（`product/analysis/shop/page.json`，已在用）：437 个字段里只有
  `adCostThis` / `refundPriceThis` / 销量，**没有平台佣金、没有净回款**，做不出利润。
- **订单接口**（已在用）：能算销售额，同样拿不到佣金和回款。

所以佣金 / 回款 / 税 / 结算周期这四个东西，只有结算中心有。

### 1.2 待补的一个小缺口

接口路径已确认，**请求体参数还差最后几个**（`timeType` / `groupId` 之类）。
赛狐对参数校验很严，少一个就返回 `code=-1 请求参数错误`。已知的字段是：

```json
{"shopIds": [], "marketplaceCodes": [], "platformShopTypes": [],
 "currency": "", "startDate": "2026-10-01", "endDate": "2026-11-30",
 "searchType": "exact", "pageNo": 1, "pageSize": 20}
```

Step 2 开头我会用浏览器打开一次「结算汇总」页抓真实请求体，10 分钟能定下来。
如果这条路走不通，退到 **B 方案**：调 `export.json` 拿赛狐导出的 Excel 再解析
（文件格式稳定，不依赖参数），或 **C 方案**：手动上传亚马逊结算报表。

### 1.3 覆盖范围风险（必须提前知道）

当前这个赛狐账号只能访问 **6 家店**（泽泽利塔 / 周志成 / 利达 / 三头牛 / 无量 / 猛男科技），
本地库里另外 10 家店查任何报表都是 0 行。所以财务页会出现「有些店铺一直同步失败」，
这是账号权限问题，不是程序 bug。**页面必须把失败原因写清楚**，不能显示成 0。

---

## 2. 数据库表结构

三张表，都加在现有 `local_store.db` 里（`init_db()` 幂等建表，老库自动升级）。

### 2.1 `finance_period_summary` · 核算主表

```sql
CREATE TABLE IF NOT EXISTS finance_period_summary (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id         TEXT    NOT NULL,
    shop_name       TEXT    NOT NULL DEFAULT '',
    account_id      TEXT    NOT NULL DEFAULT '',
    -- 周期标识：month = '2026-11'；settlement = 亚马逊 settlementId
    period_type     TEXT    NOT NULL,              -- 'month' | 'settlement'
    period_key      TEXT    NOT NULL,
    period_start    TEXT,                          -- 结算周期起（month 时为空）
    period_end      TEXT,                          -- 结算周期止
    settlement_id   TEXT,                          -- 亚马逊结算 ID（month 时为空）
    currency        TEXT    NOT NULL DEFAULT 'JPY',

    -- ===== 自动抓取字段（每次同步覆盖）=====
    gross_sales     REAL    DEFAULT 0,   -- 总销售额
    refunds         REAL    DEFAULT 0,   -- 退款额
    selling_fees    REAL    DEFAULT 0,   -- 平台佣金
    ad_spend        REAL    DEFAULT 0,   -- 广告费
    other_fees      REAL    DEFAULT 0,   -- 其它平台杂费
    tax_amount      REAL    DEFAULT 0,   -- 税金
    net_proceeds    REAL    DEFAULT 0,   -- 亚马逊净回款
    transfer_amount REAL    DEFAULT 0,   -- 实际打款
    reserve_amount  REAL    DEFAULT 0,   -- 留存金额

    -- ===== 手动录入字段（同步绝不覆盖）=====
    purchase_cost   REAL    DEFAULT 0,   -- 采购成本 RMB
    shipping_cost   REAL    DEFAULT 0,   -- 运费 RMB
    other_cost      REAL    DEFAULT 0,   -- 其他线下杂费 RMB
    remark          TEXT    DEFAULT '',

    -- ===== 汇率（行级快照，允许单行微调）=====
    exchange_rate   REAL,                -- 1 外币 = N 人民币

    -- ===== 同步状态 =====
    sync_status     TEXT    DEFAULT 'pending',   -- ok | failed | pending
    sync_error      TEXT    DEFAULT '',
    last_sync_at    TEXT,
    raw_json        TEXT,                -- 原始响应，日后补字段不用重新抓
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL,
    UNIQUE(shop_id, period_type, period_key)
);
CREATE INDEX IF NOT EXISTS idx_fin_period ON finance_period_summary(period_type, period_key);
```

**幂等核心**（这一条是整个模块的生命线）：

```sql
INSERT INTO finance_period_summary (...) VALUES (...)
ON CONFLICT(shop_id, period_type, period_key) DO UPDATE SET
    gross_sales = excluded.gross_sales,     -- 只覆盖自动字段
    refunds     = excluded.refunds,
    ...
    sync_status = excluded.sync_status,
    last_sync_at = excluded.last_sync_at,
    updated_at  = excluded.updated_at;
    -- purchase_cost / shipping_cost / other_cost / remark / exchange_rate
    -- 一个都不在 SET 里 → 手动录入永远不被同步冲掉
```

### 2.2 `finance_exchange_rate` · 汇率配置表

```sql
CREATE TABLE IF NOT EXISTS finance_exchange_rate (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    period_type TEXT    NOT NULL,           -- 'month' | 'settlement'
    period_key  TEXT    NOT NULL,
    currency    TEXT    NOT NULL DEFAULT 'JPY',
    rate        REAL    NOT NULL,           -- 1 外币 = N 人民币
    source      TEXT    DEFAULT 'manual',   -- manual | auto
    updated_at  TEXT    NOT NULL,
    UNIQUE(period_type, period_key, currency)
);
```

作用：切换周期时汇率自动带出来，不用每次重填。「一键应用到全部店铺」写这里，
单行微调只写 `finance_period_summary.exchange_rate`。

### 2.3 `finance_period_detail` · 结算明细行（多站通用的关键）

不同站点结算报告的行项目完全不一样（日本站有「付与したポイントの費用」，
美国站有 FBA Inventory Fee、Subscription 等）。所以不能把行项目写死成字段，
而是**按行存下来**，税局口径再去引用：

```sql
CREATE TABLE IF NOT EXISTS finance_period_detail (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id     TEXT    NOT NULL,
    period_type TEXT    NOT NULL,
    period_key  TEXT    NOT NULL,
    item_code   TEXT    NOT NULL,      -- 赛狐的费用分类码（稳定标识）
    item_name   TEXT    DEFAULT '',    -- 展示名（可能随语言变）
    group_name  TEXT    DEFAULT '',    -- 收入 / 支出 / 税金
    amount      REAL    DEFAULT 0,     -- 原币种金额（带符号）
    created_at  TEXT    NOT NULL,
    UNIQUE(shop_id, period_type, period_key, item_code)
);
CREATE INDEX IF NOT EXISTS idx_fin_detail ON finance_period_detail(period_type, period_key);
```

这样任何一个站点多出一个行项目，都不用改表、不用改代码。

### 2.4 `finance_tax_formula` · 税局口径配置表

```sql
CREATE TABLE IF NOT EXISTS finance_tax_formula (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    marketplace TEXT    NOT NULL,          -- JP / US / DE / default
    name        TEXT    NOT NULL DEFAULT '',
    expression  TEXT    NOT NULL,          -- 见 3.2 的表达式语法
    note        TEXT    DEFAULT '',
    updated_at  TEXT    NOT NULL,
    UNIQUE(marketplace)
);
```

默认只放一条 `default`：`gross_sales + tax_amount - expense_total`。

### 2.5 `finance_sync_log` · 同步日志表

```sql
CREATE TABLE IF NOT EXISTS finance_sync_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    TEXT    NOT NULL,      -- 一次「一键批量同步」的批次号
    shop_id     TEXT    NOT NULL,
    shop_name   TEXT    DEFAULT '',
    period_type TEXT    NOT NULL,
    period_key  TEXT    NOT NULL,
    status      TEXT    NOT NULL,      -- running | ok | failed
    message     TEXT    DEFAULT '',    -- 失败原因
    started_at  TEXT    NOT NULL,
    finished_at TEXT,
    elapsed_ms  INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_fin_log_batch ON finance_sync_log(batch_id);
```

---

## 3. 计算口径

全部在后端算好返回，前端只负责显示（避免两边算法漂移）：

```
回款折算(RMB)  = net_proceeds × exchange_rate
净利润(RMB)    = 回款折算 - purchase_cost - shipping_cost - other_cost
净利润率(%)    = 净利润 / (gross_sales × exchange_rate) × 100
亚马逊预计回款 = net_proceeds（原币种）
```

KPI 卡片四项 = 当前筛选行的求和（利润率用「总净利润 / 总销售额折算」重算，
不是各行利润率的平均值）。

### 3.1 税局申报额（按站点可配置）

你说得对，这个不能写死成日本站的公式。做成**表达式**，每个站点一条：

表达式里可用的名字：

| 名字 | 含义 |
| --- | --- |
| `gross_sales` | 收入合计 |
| `refunds` | 退款额 |
| `selling_fees` | 平台佣金 |
| `ad_spend` | 广告费 |
| `other_fees` | 其它平台杂费 |
| `tax_amount` | 税金 |
| `net_proceeds` | 亚马逊净回款 |
| `transfer_amount` | 实际打款 |
| `expense_total` | 支出合计（= 佣金 + 广告费 + 其它杂费，取绝对值） |
| `item.<code>` | 任意明细行项目，例如 `item.POINTS_COST` |

默认公式：`gross_sales + tax_amount - expense_total`

日本站如果要显式带上ポイント費用，就配 `gross_sales + item.POINTS_COST + tax_amount - expense_total`
—— **但这条要先验证会不会重复扣**（见 3.2）。

实现约束：**不用 `eval`**。自己写一个只认「数字 + 上面这些名字 + `+ - * / ( )`」的
小解析器，遇到不认识的名字直接报错，避免把用户输入当代码跑。

### 3.2 一个必须先用真实数据验证的点

按你截图的小计反推：

```
收入合计 1,136,411 = 入金額小计 1,206,436 - 支払額小计 70,025
70,025 = 55,954(返金) + 909(配送料の返金額) + 13,162(付与したポイントの費用)
```

也就是说 **「付与したポイントの費用」已经含在收入合计里了**。如果公式再单独
加一次 `-13,162`，等于重复扣一遍（算出 747,174，而不是 760,336）。

所以 Step 2 的第一个动作是：拿一家店真实的结算数据，验证
`gross_sales` 是否已经包含 points 那一行。结论出来后：

- 已包含 → 日本站公式用 `gross_sales + tax_amount - expense_total`
- 未包含 → 用 `gross_sales + item.POINTS_COST + tax_amount - expense_total`

两种情况都能配，不用改代码。

---

## 4. 接口定义

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/finance/periods?period_type=month\|settlement` | 周期下拉数据源 |
| GET | `/api/finance/rows?period_type=&period_key=&shop_ids=` | 主表 + 合计 + KPI |
| POST | `/api/finance/costs` | 行内编辑保存（只更新传入的字段） |
| POST | `/api/finance/rate` | 设置周期汇率（`apply_all` 决定是否应用到全部行） |
| POST | `/api/finance/sync` | 一键批量同步，返回 `batch_id`，后台异步跑 |
| GET | `/api/finance/sync/{batch_id}` | 同步进度（每店状态 + 最后更新时间） |
| POST | `/api/finance/sync/retry` | 单店重试 |
| GET | `/api/finance/export?period_type=&period_key=` | 导出 Excel |
| GET | `/api/finance/tax-formula?marketplace=JP` | 读该站点的税局口径 |
| POST | `/api/finance/tax-formula` | 保存税局口径（校验表达式合法性） |
| GET | `/api/finance/details?shop_id=&period_type=&period_key=` | 单店的结算明细行（点击行展开看构成） |

### 4.1 `GET /api/finance/rows` 返回结构

```json
{
  "ok": true,
  "period_type": "settlement",
  "period_key": "12345678901",
  "period": {"start": "2026-10-01", "end": "2026-11-30", "label": "2026-10-01 ~ 2026-11-30"},
  "rate": 0.0472,
  "rows": [{
    "shop_id": "560591", "shop_name": "大成-JP",
    "currency": "JPY",
    "gross_sales": 1136411, "refunds": -55954, "selling_fees": -79686,
    "ad_spend": -401548, "other_fees": -9510, "tax_amount": 114895,
    "net_proceeds": 465701,
    "purchase_cost": 20000, "shipping_cost": 3000, "other_cost": 0,
    "remark": "",
    "exchange_rate": 0.0472,
    "net_rmb": 19981.09, "profit_rmb": -3018.91, "profit_rate": -0.056,
    "tax_base": 760336, "tax_base_rmb": 35887.86,
    "tax_formula": "gross_sales + tax_amount - expense_total",
    "sync_status": "ok", "sync_error": "", "last_sync_at": "2026-12-01T09:00:00"
  }],
  "total": {"gross_sales": 0, "net_rmb": 0, "profit_rmb": 0, "profit_rate": 0,
            "tax_base": 0},
  "summary": {"shops": 6, "ok": 5, "failed": 1}
}
```

### 4.2 `POST /api/finance/costs`

```json
{"shop_id": "560591", "period_type": "month", "period_key": "2026-11",
 "purchase_cost": 20000, "shipping_cost": 3000, "other_cost": 0,
 "remark": "11 月补单", "exchange_rate": 0.0472}
```

只更新请求里出现的字段（`null` / 缺省 = 不动），返回该行重算后的
`net_rmb / profit_rmb / profit_rate`，前端直接替换，不整表刷新。

---

## 5. 抓取与容错

- 一个店铺一个事务，单店失败只写 `finance_sync_log.status='failed'` + 原因，**不阻塞**其它店。
- 店铺串行 + 每次间隔 0.3s（赛狐对并发敏感，之前搜索词并发拉漏数据踩过坑）。
- 单店超时 60s，重试 1 次。
- 定时任务：每日 03:00 拉「当月增量 + 最近一个已完成的结算周期」，
  挂在现有 `core/scheduler.py` 上，不新起调度器。

---

## 6. 两个视角怎么取数

| | 按自然月 | 按结算周期 |
| --- | --- | --- |
| 时间选择器 | `YYYY-MM` | 下拉：`2026-11-17 ~ 2026-12-01（Settlement 12495044923）` |
| 数据来源 | 结算周期**结束日**落在该月内的记录汇总 | 单条结算记录 |
| 优点 | 和财务做账月份对齐 | 和亚马逊打款一一对应，能对账 |
| 缺点 | 结算周期跨月，归集有偏差 | 一个周期可能跨两个月 |

自然月是「把该月内结束的结算周期加总」，不按天数分摊（分摊会让数字和亚马逊后台
对不上，反而更难解释）。

### 6.1 结算周期 → 卖货日期（算账必需）

一个结算周期（如 `2026/11/17 ~ 2026/12/01`）里结算的钱，对应的**下单日期是更早的**。
亚马逊后台只给结算周期，不给「这批钱是哪几天卖出来的」，所以要做一次反查：

```
结算明细 transactionType ∈ {Order, Refund}  →  取出 distinct orderId
        ↓  订单接口 searchType=amazonOrderId + searchContent=<单个订单号>
        下单日期 purchaseDate
        ↓
卖货日期范围 = min(下单日期) ~ max(下单日期)
```

实测：`250-1901559-3657433` 落在结算周期 11/17~12/01，它的 `purchaseDate` 是
`2026-11-18`，对得上。

注意两个坑：

- 订单接口的批量字段是 **`searchContent`（单数，字符串）**，传数组 `searchContents`
  会被忽略，直接返回 50 条无关订单。
- 逐个订单号查太慢（一个周期上千行明细）。所以按 **日期区间** 拉一次订单
  （周期起 -120 天 ~ 周期末 +7 天），在本地建 `orderId → 下单日期` 映射再匹配。
  命中率低于 90% 时页面提示「部分订单未匹配到下单日期」，不假装 100%。

页面呈现：结算周期那一行显示

```
结算周期  2026/11/17 ~ 2026/12/01
卖货日期  2026/11/03 ~ 2026/11/26   （覆盖 428/441 单）
```

自然月视角不需要这个（月份本身就是卖货维度）。

---

## 7. 已确认的决定（2026-12-01）

| 项 | 结论 |
| --- | --- |
| 数据源 | **赛狐结算中心**（`/api/settlementSummary/*`），A 方案 |
| 自然月归集 | **按结算周期结束日归月**（10-01~11-30 整体算 11 月） |
| 税局口径 | **按站点可配置表达式**，不写死日本站公式；默认 `gross_sales + tax_amount - expense_total` |
| 多站通用 | 明细行项目单独建表存，新站点加行项目不用改表 |

### 仍待 Step 2 用真实数据回答的 1 个问题

「付与したポイントの費用」是否已被 `gross_sales` 包含（决定日本站公式要不要单独加
`item.POINTS_COST`）。两种都能配，不影响开工。
