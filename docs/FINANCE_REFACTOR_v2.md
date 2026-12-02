# 财务核算重构 · 接口方案（已实施）

> 版本：v2 · 2026-12-02
> 状态：**已于 v2.18.0 实施完成**（两张表 + 双视图前端 + 旧数据迁移 + 82 项验收测试）
> 本文只讲「数据从哪个接口来、字段怎么映射、哪些拿不到」，不含 UI 与表结构细节。

## 实施结果（2026-12-02）

| 项 | 结果 |
| --- | --- |
| 月度利润数据源 | `finAmz/shopSummary/queryPage`，`startTime=endTime=YYYYMM`，返回 `bizDate` 即自然月 |
| 结算对账数据源 | `settlementSummary/selectGroupPage`，一行一张 Settlement ID |
| 在途资金 | `settlement/getSettlementBoard`，未结算 + 延迟交易 |
| 表结构 | `monthly_profit_records`（UNIQUE shop_id+biz_month）/ `settlement_reconciliations`（UNIQUE shop_id+settlement_id） |
| 旧表 | `finance_period_summary` 只读保留，手动成本由 `migrate_legacy_costs()` 搬走（不覆盖已存在） |
| 店铺覆盖 | 16 家中 6 家有数据（三头牛/利达/周志成/无量/泽泽利塔/猛男科技），其余 10 家两个接口都返回空 = 权限问题 |
| 验收 | 全量 614 项通过，其中财务 v2 专项 82 项 |

**实施中修正的两个口径问题**

1. `accountNetIncome` 含期初余额，不能当本期净收入。改为 `accountIncome + accountRefund + accountExpenditure`。
2. `other_fees` 必须从 `collection` 倒减，不能从 `expensesSumFee` 倒减。
   `incomeSumFee` 里埋着积分成本（`costOfPointsGranted`，负数）这类不单列的费用项，
   按支出合计倒减会让列相加与平台净收入差一截（实测猛男科技差 10,489）。

---

---

## 一、先确认你说的那个问题：确实存在

现在的「按自然月」在 `core/finance_sync.py` 里是这么取的：

```python
# 只保留落在目标周期里的结算记录
picked = [g for g in groups if finance.month_of(_day(g.get("groupEndStr"))) == period_key]
```

也就是**把「结算结束日落在该月」的 14 天结算单加起来当月度数据**。跨月那几天要么多算要么漏算，
而且每家店结算日不同，凑出来的月份边界也不一样。你的判断是对的，这块必须换数据源。

---

## 二、视图 1（月度利润）：新数据源已找到

### 接口

```
POST https://www.sellfox.com/api/gw/sellfox/sellfox-fin-amazon/sellfox/finAmz/shopSummary/queryPage
```

请求体：

```json
{
  "shopIds": ["563248"],
  "startTime": "202611",
  "endTime": "202611",
  "caliberType": "settlement",
  "marketplaceIds": [],
  "currency": "",
  "checkStateList": [],
  "pageSize": 100,
  "pageNo": 1,
  "orderBy": "",
  "desc": true
}
```

**关键点**：`startTime` / `endTime` 是 `YYYYMM`，一行 = 一店一月，返回的 `bizDate` 就是 `"2026-11"`。
这是严格自然月，跟结算周期完全无关。

### 字段映射（实测 2026-11 大成-JP 验算过）

| 你要的列 | 接口字段 | 实测值 |
| --- | --- | --- |
| 商品销售额 | `fbmSales` + `fbaSales` | 1,342,766 |
| 税费 | `productTax` + `productTaxRefund` | 134,996 − 3,192 = 131,804 |
| 退款额 | `fbmSalesRefund` + `fbaSalesRefund` | −31,933 |
| 平台佣金 | `fbmCommission` + `fbaCommission` + `commissionRefundSales` | −219,086 + 3,833 |
| 广告费 | `cpcCost` + `cpcCostRefund` | −300,545 |
| 其他杂费 | `serviceFee` + `refundManagementFee` + `fbaTransaction` + `otherTransaction` + … | −4,900 −385 −1,134 |
| 运费收入 | `shippingCredits` | 7,272 |
| 积分成本 | `costOfPointsGranted` + `costOfPointsGrantedRefund` | −14,717 + 352 |
| 收入合计 | `incomeSumFee` | 1,303,740 |
| 支出合计 | `expensesSumFee` | −522,217 |
| 税合计 | `taxSumFee` | 131,804 |
| **本月平台净收入** | **`collection`** | **913,327** |
| 转账合计 | `transferSumFee` | −944,345 |
| 对账状态 | `checkState` | 未对账 |

### 自洽验算（三个等式全部成立）

```
incomeSumFee  = 1,342,766 − 31,933 + 7,272 − 14,717 + 352        = 1,303,740  ✓
expensesSumFee= −219,086 − 300,545 − 4,900 − 385 − 1,134 + 3,833 = −522,217  ✓
collection    = 1,303,740 − 522,217 + 131,804                    =   913,327  ✓
```

**建议「本月平台净收入」直接取 `collection`**，而不是自己按 `销售额 + 税 − 退款 − 佣金 − 广告 − 杂费`
重算。因为 `collection` 还含了运费收入、积分成本、赔偿这些项，自己算会漏。

### 开票参考口径

`净销售额 = (fbmSales + fbaSales) − (fbmSalesRefund + fbaSalesRefund)`，
是否含税做成开关（含税则加 `taxSumFee`）。**不减佣金和广告费**，按你说的。

### 账户类型

`shopSummary` **没有** `accountType` 字段，它是把标准订单和发票订单合并后的数。
如果一定要拆，得走交易明细（见第六节缺口 3）。

---

## 三、视图 2（结算对账）：沿用现有接口，但有个口径 bug 要修

### 接口

```
POST .../settlementSummary/selectGroupPage
```

请求体沿用现有的 `_group_body()`，`timeType` 可选：

- `settlementStartTime`（按结算开始日筛，现在用的）
- 需要按打款月份筛时改 `timeType`，我实测支持传 `fundTransferTime` 之外的值，需要你确认按哪个维度筛

### 字段映射

| 你要的列 | 接口字段 | 说明 |
| --- | --- | --- |
| 店铺名称 | `storeName` | |
| 账户类型 | `accountType` / `accountTypeStr` | 实测 28 条全是 `StandardOrder` / 标准订单 |
| Settlement ID | `settlementId` | |
| 结算起止 | `siteGroupStartStr` ~ `siteGroupEndStr` | **站点时间**，比 `groupStartStr`（UTC）更适合给人看 |
| 周期状态 | `processingStatusStr` | 已结算 / 未结算 |
| 期初余额 | `beginningBalance` | |
| 本期销售额 | `accountIncome` | |
| 本期退款 | `accountRefund` | 负数 |
| 本期支出 | `accountExpenditure` | 负数 |
| 本期净收入 | `accountIncome + accountRefund + accountExpenditure` | **不能用 `accountNetIncome`，见下** |
| 本期应转账 | `transferAmount` | |
| 期末余额 | `endingBalance` | |
| 转账状态 | `fundTransferStatusStr` | 转账成功 / 未转账 / 转账未知 |
| 实际转账日期 | `utcFundTransferDateStr` / `siteFundTransferDateStr` | 未结算时为 `None` |

### ⚠️ 必须修的 bug：`accountNetIncome` 包含期初余额

实测猛男科技 2026/11/03 ~ 11/10：

```
beginningBalance    = 657,155
accountIncome       = 187,189
accountRefund       =  -4,647
accountExpenditure  = -10,118
accountNetIncome    = 829,579   ← 657,155 + 187,189 − 4,647 − 10,118
transferAmount      = 829,579
```

**`accountNetIncome` = 期初余额 + 本期收支**，不是「本期净收入」。
现在代码把它当净收入用，在做「期初 + 净收入 − 预留 = 应转账」这个勾稽时会**把期初余额算两遍**。

修正后：

```
本期净收入   = accountIncome + accountRefund + accountExpenditure   = 172,424
本期应转账   = beginningBalance + 本期净收入 − 预留金额              = 829,579
```

---

## 四、资金勾稽摘要条：有现成接口

```
POST .../settlement/getSettlementBoard
body: {"shopIds": [], "timeType": "settlementStartTime", "startTime": "...", "endTime": "...", "status": ""}
```

返回：

| 字段 | 含义 |
| --- | --- |
| `totalSettlement` | 全部结算汇总（accountIncome / accountRefund / accountExpenditure / totalAmount） |
| `finishSettlement` | 已结算部分 |
| `unfinishedSettlement` | **未结算部分（= 在途）** |
| `delayFee` + `delayFeeShopList` | **延迟交易金额**，按店铺列出 |

**建议「当前在途资金」= `unfinishedSettlement.totalAmount` + `delayFee`**，
这两个正好对应「已产生但还没打款的钱」和「延迟结算的钱」。

---

## 五、必须告诉你的两件事（影响验收预期）

### 1. 当前账号只有 6 家店能拉到财务数据，不是周期问题

我逐店显式传 `shop_id` 验过，两个接口的结果完全一致：

| 店铺 | 月度汇总（2026-11） | 结算单（10-11 月） |
| --- | --- | --- |
| 三头牛-JP | 销售额 950,616 | 5 条 |
| 利达-JP | 销售额 1,246,428 | 5 条 |
| 周志成-JP | 销售额 879,367 | 5 条 |
| 无量-JP | 销售额 1,497,379 | 5 条 |
| 泽泽利塔-JP | 销售额 585,737 | 5 条 |
| 猛男科技-JP | 销售额 958,483 | 3 条 |
| 其余 10 家（中安/大成/盈馨/耐耐/兜兜/赖皮蛇/枳枳/汇富/裂痕/天孜寨） | **空** | **0 条** |

所以重构之后，「16 家店里 10 家没数据」这个现象**不会消失**——它跟自然月还是结算周期无关，
是这些店在当前赛狐账号（`acc_dbfdc9e1`）下没有财务数据授权。

如果要让它们有数据，得在赛狐后台给这个账号开这几家店的财务权限，或者换账号。

### 2. `shopIds: []` 不可靠

不传 `shopIds` 时，赛狐返回的是「后台当前勾选的那组店铺」，我在不同时间调用拿到了两批**完全不同**的店。
所以同步必须**逐店显式传 `shopIds: [id]`**，不能用空数组图省事。
（现在 `sync_shop_period` 已经是逐店传的，这点没问题；但 `fetch_available_periods` 用的是空数组，要改。）

---

## 六、拿不到的三个字段（需要你决定怎么办）

| 字段 | 情况 | 建议方案 |
| --- | --- | --- |
| **账户级预留金额** | 赛狐全部接口都没有这个字段。`transactionFeeCatList` 的费用分类里有「预留金额」这个词，但那是交易明细的分类名，结算单和看板接口都不返回 | A. 用 `beginningBalance + 本期净收入 − transferAmount` 反推（差额即预留），标注「推算值」<br>B. 该列留空，只显示「—」<br>C. 手动录入 |
| **计划转账日期** | 只有 `utcFundTransferDateStr`（**实际**转账日期）。进行中的结算单这个字段是 `None` | A. 只显示实际转账日期，计划日期留空<br>B. 按亚马逊规则（结算结束后 14 天）估算，标注「预估」 |
| **发票/企业购账户类型** | 28 条结算单全是 `StandardOrder`。可能是当前 6 家店都只有标准订单，也可能赛狐不区分 | 先按 `accountTypeStr` 原样展示，等有发票店铺的数据再验证 |

---

## 七、改造步骤（确认后执行）

1. **新建两张表，互不覆盖**
   - `monthly_profit_records`：主键 `(shop_id, biz_month)`，放自动抓取字段 + 手动成本 + 汇率 + 备注
   - `settlement_reconciliations`：主键 `(shop_id, settlement_id)`，放结算单字段 + 出纳对账字段
   - 旧表 `finance_period_summary` 保留只读，手动成本按 `(shop_id, month)` 迁移过去后归档

2. **新增抓取函数**
   - `fetch_shop_month_summary(shop_id, month)` → 走 `shopSummary/queryPage`
   - `fetch_settlement_list(shop_id, start, end, time_type)` → 走 `settlementSummary/selectGroupPage`
   - `fetch_settlement_board(start, end)` → 走 `settlement/getSettlementBoard`

3. **口径修正**
   - 本期净收入改 `accountIncome + accountRefund + accountExpenditure`
   - 月度净收入直接取 `collection`
   - 开票口径按开关算，不减佣金广告

4. **前端拆成两个 Tab**
   - Tab 1「月度利润」：保留成本录入、汇率、利润、利润率；周期列固定 `2026-11-01 ~ 2026-11-30`
   - Tab 2「结算对账」：**移除**成本/运费/利润列，加出纳对账四列
   - 顶部资金勾稽条

5. **数据迁移 + 回归**
   - 迁移现有 6 家店已录的成本
   - 全量测试补新用例，旧的 `test_13_finance.py` 里关于「自然月拼接」的断言要改写

---

## 八、已拍板的四件事

| 问题 | 决定 |
| --- | --- |
| 预留金额 | **反推并标注推算值**：`期初余额 + 本期净收入 − 应转账金额`，列头标「推算」 |
| 计划转账日期 | **只显示实际转账日期**，进行中的显示「—」，不猜 |
| 视图 2 筛选维度 | **两个都支持，可切换**：按结算开始日 / 按打款月份 |
| 店铺范围 | **先按 6 家做**，其余 10 家在页面上标「当前账号无财务数据权限」 |

### 按上述决定落地的细节

**预留金额（推算）**

```
reserve_amount = beginningBalance + net_income − transferAmount
net_income     = accountIncome + accountRefund + accountExpenditure
```

- 结果为正 = 亚马逊扣留的预留金；为负 = 释放了之前扣留的钱
- 数据库存 `reserve_amount` + `reserve_is_derived=1`，前端列头显示「预留金额（推算）」并加悬停说明
- 结算单已结算且 `endingBalance = 0` 时，反推值应为 0，可作自检

**视图 2 筛选维度**

`settlementSummary/selectGroupPage` 的 `timeType` 已实测，三个值语义都正确：

| 筛选方式 | `timeType` | 实测验证（三头牛 563248） |
| --- | --- | --- |
| 按结算开始日 | `settlementStartTime` | 筛 `2026-11-12` → 命中开始日为 11/12 的那条 ✓ |
| 按打款月份 | `transferTime` | 筛 `2026-11-13` → 命中转账日为 11/13 的那条 ✓ |
| 按结算结束日 | `settlementEndTime` | 筛 `2026-11-12` → 命中结束日为 11/12 的那条 ✓ |

`fundTransferTime` / `fundTransferDate` 都不合法，会返回 `code=1 筛选时间类型字段不合法`。

**6 家店之外的店铺**

- 同步时对每个店铺都发起请求，返回空就写 `no_permission` 状态
- 前端在店铺列显示灰色「无财务权限」标记，悬停提示去赛狐开授权
- 不写成「失败」，避免一片红

