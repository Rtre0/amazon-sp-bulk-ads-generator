"""SQLite 本地数据持久化层。

四张核心表：
1. ``shops`` — 店铺注册表（shop_id / shop_name / 站点 / 最后同步时间）
2. ``products`` — 商品库（服务于自动广告模块），(shop_id, msku, asin) 联合唯一索引，
   增量去重：已存在的旧商品直接跳过，不覆盖用户已微调过的中文品名。
3. ``ad_search_terms_daily`` — 每日「用户搜索词」维度报告（手动广告模块）。
4. ``ad_search_asin_daily`` — 每日「投放产生 ASIN」维度报告（手动广告模块）。
   两个维度来自赛狐同一接口的不同 ``searchQueryType``，必须分开存，不能混进一张表。

设计原则
--------
- 全部用标准库 ``sqlite3``，无需额外依赖（SQLAlchemy 留作可选）。
- 线程安全：每次操作 ``with get_conn()`` 自动 commit / close。
- 搜索词/ASIN 日报用 ``ON CONFLICT DO UPDATE``：赛狐会回溯修正历史报表，
  重复同步要能覆盖旧指标，同时保证入库计数真实。
- 查询支持「按天明细」和「区间汇总」两种口径；后者用 GROUP BY 把所选日期
  区间内的同一词/ASIN 汇总成一行，对齐赛狐区间报表，并用 ``order_dates``
  补上「出单时间」（赛狐区间行不带这个信息）。
- 所有表都带 ``created_at`` 时间戳，便于追踪入库时间。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 数据库文件位置
#   统一走 core.paths：设了 SELLFOX_HOME 就在项目外，否则仍在项目内（向后兼容）
# ---------------------------------------------------------------------------
from core.paths import BASE_DIR, DATA_DIR as DB_DIR, DB_PATH  # noqa: E402

# 线程锁（sqlite3 默认不允许跨线程共享连接）
_local = threading.local()


def _ensure_dirs() -> None:
    os.makedirs(DB_DIR, exist_ok=True)


def get_conn() -> sqlite3.Connection:
    """获取当前线程的 SQLite 连接（线程隔离）。"""
    if not hasattr(_local, "conn") or _local.conn is None:
        _ensure_dirs()
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
    return _local.conn


def init_db() -> None:
    """建表（幂等，重复调用安全）。"""
    conn = get_conn()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS shops (
            shop_id     TEXT PRIMARY KEY,
            shop_name   TEXT NOT NULL DEFAULT '',
            marketplace TEXT NOT NULL DEFAULT 'A1VC38T7YXB528',
            last_product_sync  TEXT,
            last_search_sync   TEXT,
            created_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS products (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id         TEXT NOT NULL,
            shop_name       TEXT NOT NULL DEFAULT '',
            item_type       TEXT,
            parent_asin     TEXT,
            asin            TEXT,
            msku            TEXT,
            sku             TEXT,
            parent_sku      TEXT,
            raw_title       TEXT,
            clean_zh_name   TEXT,
            price           REAL DEFAULT 0,
            image_url       TEXT,
            online_status   TEXT,
            created_at      TEXT NOT NULL,
            UNIQUE(shop_id, msku, asin)
        );

        CREATE INDEX IF NOT EXISTS idx_products_shop     ON products(shop_id);
        CREATE INDEX IF NOT EXISTS idx_products_parent   ON products(shop_id, parent_sku);

        CREATE TABLE IF NOT EXISTS ad_search_terms_daily (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            report_date     TEXT NOT NULL,
            shop_id         TEXT NOT NULL,
            shop_name       TEXT NOT NULL DEFAULT '',
            campaign_id     TEXT,
            campaign_name   TEXT,
            group_id        TEXT,
            group_name      TEXT,
            search_term     TEXT,
            match_type      TEXT,
            impressions     INTEGER DEFAULT 0,
            clicks          INTEGER DEFAULT 0,
            ctr             REAL,
            ad_cost         REAL DEFAULT 0,
            cpc             REAL,
            ad_orders       INTEGER DEFAULT 0,
            ad_sales        REAL DEFAULT 0,
            cvr             REAL,
            acos            REAL,
            roas            REAL,
            suggested_bid   REAL,
            asin            TEXT,
            msku            TEXT,
            created_at      TEXT NOT NULL,
            UNIQUE(report_date, shop_id, search_term, campaign_id, match_type)
        );

        CREATE INDEX IF NOT EXISTS idx_st_date_shop  ON ad_search_terms_daily(report_date, shop_id);
        CREATE INDEX IF NOT EXISTS idx_st_shop       ON ad_search_terms_daily(shop_id);
        CREATE INDEX IF NOT EXISTS idx_st_orders     ON ad_search_terms_daily(ad_orders);

        -- v2.2：赛狐「投放产生 ASIN」维度（searchQueryType=searchAsin）。
        -- 与搜索词维度分开存，避免污染 ad_search_terms_daily 的唯一键，
        -- 也不会影响自动广告模块原有的任何查询。
        CREATE TABLE IF NOT EXISTS ad_search_asin_daily (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            report_date     TEXT NOT NULL,
            shop_id         TEXT NOT NULL,
            shop_name       TEXT NOT NULL DEFAULT '',
            campaign_id     TEXT,
            campaign_name   TEXT,
            group_id        TEXT,
            group_name      TEXT,
            target_asin     TEXT,          -- 投放产生的商品页 ASIN（接口 query）
            targeting_expression TEXT,    -- substitutes / asin="B0..." / close-match
            targeting_type  TEXT,          -- spTargeting / spQuery
            match_type      TEXT,
            impressions     INTEGER DEFAULT 0,
            clicks          INTEGER DEFAULT 0,
            ctr             REAL,
            ad_cost         REAL DEFAULT 0,
            cpc             REAL,
            ad_orders       INTEGER DEFAULT 0,
            ad_sales        REAL DEFAULT 0,
            cvr             REAL,
            acos            REAL,
            roas            REAL,
            suggested_bid   REAL,
            price           REAL,          -- 竞品价（ASIN 维度特有）
            asin_rating     REAL,
            rating_count    INTEGER,
            asin            TEXT,          -- 自家广告商品 ASIN
            msku            TEXT,
            created_at      TEXT NOT NULL,
            UNIQUE(report_date, shop_id, target_asin, campaign_id, targeting_expression)
        );

        CREATE INDEX IF NOT EXISTS idx_sa_date_shop ON ad_search_asin_daily(report_date, shop_id);
        CREATE INDEX IF NOT EXISTS idx_sa_orders    ON ad_search_asin_daily(ad_orders);

        -- ===================================================================
        -- 财务核算（v2.17）：亚马逊结算数据 + 手工成本 + 汇率 → 利润
        -- 五张表分工：
        --   finance_period_summary 一行 = 一个店铺的一个核算周期（主表）
        --   finance_period_detail  一行 = 一笔结算费用（保留多站点行项目差异）
        --   finance_exchange_rate  一个周期一个币种一条汇率
        --   finance_tax_formula    按站点配置的「税局申报额」表达式
        --   finance_sync_log       一次批量同步里每个店铺一条结果
        -- ===================================================================
        CREATE TABLE IF NOT EXISTS finance_period_summary (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id         TEXT    NOT NULL,
            shop_name       TEXT    NOT NULL DEFAULT '',
            account_id      TEXT    NOT NULL DEFAULT '',
            -- month = '2026-11'；settlement = 亚马逊 settlementId
            period_type     TEXT    NOT NULL,
            period_key      TEXT    NOT NULL,
            period_start    TEXT,
            period_end      TEXT,
            settlement_id   TEXT,
            currency        TEXT    NOT NULL DEFAULT 'JPY',
            marketplace     TEXT    NOT NULL DEFAULT '',   -- 日本 / 美国 …
            -- ===== 自动抓取字段（每次同步覆盖）=====
            gross_sales     REAL    DEFAULT 0,   -- accountIncome    销售额
            refunds         REAL    DEFAULT 0,   -- accountRefund    退款
            expense_total   REAL    DEFAULT 0,   -- accountExpenditure 支出（正数存）
            selling_fees    REAL    DEFAULT 0,   -- 佣金
            ad_spend        REAL    DEFAULT 0,   -- 广告费
            other_fees      REAL    DEFAULT 0,   -- 其它平台杂费
            tax_amount      REAL    DEFAULT 0,   -- 税金
            net_proceeds    REAL    DEFAULT 0,   -- accountNetIncome 净收入
            transfer_amount REAL    DEFAULT 0,   -- transferAmount   转账
            beginning_balance REAL  DEFAULT 0,   -- beginningBalance 期初余额
            -- ===== 卖货日期（结算周期反查下单日期）=====
            sale_date_start TEXT,
            sale_date_end   TEXT,
            sale_order_count INTEGER DEFAULT 0,
            sale_order_matched INTEGER DEFAULT 0,
            -- ===== 手动录入字段（同步绝不覆盖）=====
            purchase_cost   REAL    DEFAULT 0,
            shipping_cost   REAL    DEFAULT 0,
            other_cost      REAL    DEFAULT 0,
            remark          TEXT    DEFAULT '',
            exchange_rate   REAL,
            -- ===== 状态 =====
            sync_status     TEXT    DEFAULT 'pending',
            sync_error      TEXT    DEFAULT '',
            last_sync_at    TEXT,
            raw_json        TEXT,
            created_at      TEXT    NOT NULL,
            updated_at      TEXT    NOT NULL,
            UNIQUE(shop_id, period_type, period_key)
        );
        CREATE INDEX IF NOT EXISTS idx_fin_period
            ON finance_period_summary(period_type, period_key);
        CREATE INDEX IF NOT EXISTS idx_fin_period_shop
            ON finance_period_summary(shop_id);

        CREATE TABLE IF NOT EXISTS finance_period_detail (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id     TEXT    NOT NULL,
            period_type TEXT    NOT NULL,
            period_key  TEXT    NOT NULL,
            item_code   TEXT    NOT NULL,
            item_name   TEXT    DEFAULT '',
            group_name  TEXT    DEFAULT '',
            amount      REAL    DEFAULT 0,
            order_count INTEGER DEFAULT 0,
            created_at  TEXT    NOT NULL,
            UNIQUE(shop_id, period_type, period_key, item_code)
        );
        CREATE INDEX IF NOT EXISTS idx_fin_detail
            ON finance_period_detail(period_type, period_key);

        CREATE TABLE IF NOT EXISTS finance_exchange_rate (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            period_type TEXT    NOT NULL,
            period_key  TEXT    NOT NULL,
            currency    TEXT    NOT NULL DEFAULT 'JPY',
            rate        REAL    NOT NULL,
            source      TEXT    DEFAULT 'manual',
            updated_at  TEXT    NOT NULL,
            UNIQUE(period_type, period_key, currency)
        );

        CREATE TABLE IF NOT EXISTS finance_tax_formula (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            marketplace TEXT    NOT NULL,
            name        TEXT    NOT NULL DEFAULT '',
            expression  TEXT    NOT NULL,
            note        TEXT    DEFAULT '',
            updated_at  TEXT    NOT NULL,
            UNIQUE(marketplace)
        );

        CREATE TABLE IF NOT EXISTS finance_sync_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id    TEXT    NOT NULL,
            shop_id     TEXT    NOT NULL,
            shop_name   TEXT    DEFAULT '',
            period_type TEXT    NOT NULL,
            period_key  TEXT    NOT NULL,
            status      TEXT    NOT NULL,
            message     TEXT    DEFAULT '',
            started_at  TEXT    NOT NULL,
            finished_at TEXT,
            elapsed_ms  INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_fin_log_batch ON finance_sync_log(batch_id);

        -- ===================================================================
        -- 财务核算 v2.18：职责分离的两张表
        --   monthly_profit_records        一行 = 一店一自然月（权责发生制，算利润/开票）
        --   settlement_reconciliations    一行 = 一张结算单（收付实现制，对账打款）
        -- 两张表**互不覆盖**：月度表只有成本和汇率，结算表只有出纳对账字段。
        -- 旧表 finance_period_summary 保留只读，成本迁移后不再写入。
        -- ===================================================================
        CREATE TABLE IF NOT EXISTS monthly_profit_records (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id         TEXT    NOT NULL,
            shop_name       TEXT    NOT NULL DEFAULT '',
            -- 业务月份 '2026-11'，严格自然月，跟结算周期无关
            biz_month       TEXT    NOT NULL,
            currency        TEXT    NOT NULL DEFAULT 'JPY',
            marketplace_id  TEXT    NOT NULL DEFAULT '',
            marketplace     TEXT    NOT NULL DEFAULT '',
            -- ===== 自动抓取（每次同步覆盖，来自 finAmz/shopSummary）=====
            gross_sales     REAL    DEFAULT 0,   -- fbmSales + fbaSales
            refunds         REAL    DEFAULT 0,   -- fbmSalesRefund + fbaSalesRefund（负数）
            sales_tax       REAL    DEFAULT 0,   -- productTax + productTaxRefund（净额）
            commission      REAL    DEFAULT 0,   -- fbmCommission + fbaCommission + commissionRefundSales
            ad_spend        REAL    DEFAULT 0,   -- cpcCost + cpcCostRefund
            other_fees      REAL    DEFAULT 0,   -- serviceFee + refundManagementFee + fbaTransaction + …
            shipping_credits REAL   DEFAULT 0,   -- shippingCredits 运费收入
            points_cost     REAL    DEFAULT 0,   -- costOfPointsGranted + refund
            income_total    REAL    DEFAULT 0,   -- incomeSumFee   收入合计
            expense_total   REAL    DEFAULT 0,   -- expensesSumFee 支出合计（负数）
            tax_total       REAL    DEFAULT 0,   -- taxSumFee      税合计
            net_revenue     REAL    DEFAULT 0,   -- collection     平台净收入
            transfer_total  REAL    DEFAULT 0,   -- transferSumFee 转账合计
            check_state     TEXT    DEFAULT '',  -- checkState 对账状态
            -- ===== 手动录入（同步绝不覆盖）=====
            exchange_rate   REAL,                -- 本月记账汇率
            purchase_cost   REAL    DEFAULT 0,   -- 采购成本(¥)
            shipping_cost   REAL    DEFAULT 0,   -- 运费(¥)
            other_cost      REAL    DEFAULT 0,   -- 其他线下成本(¥)
            remark          TEXT    DEFAULT '',
            -- ===== 状态 =====
            sync_status     TEXT    DEFAULT 'pending',  -- ok/no_permission/failed
            sync_error      TEXT    DEFAULT '',
            raw_json        TEXT,
            synced_at       TEXT,
            created_at      TEXT    NOT NULL,
            updated_at      TEXT    NOT NULL,
            UNIQUE(shop_id, biz_month)
        );
        CREATE INDEX IF NOT EXISTS idx_month_profit_month
            ON monthly_profit_records(biz_month);

        CREATE TABLE IF NOT EXISTS settlement_reconciliations (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id         TEXT    NOT NULL,
            shop_name       TEXT    NOT NULL DEFAULT '',
            settlement_id   TEXT    NOT NULL,
            account_type    TEXT    DEFAULT '',   -- StandardOrder / InvoiceOrder
            account_type_str TEXT   DEFAULT '',   -- 标准订单 / 发票订单
            currency        TEXT    NOT NULL DEFAULT 'JPY',
            marketplace_id  TEXT    NOT NULL DEFAULT '',
            -- 结算周期（站点时间，给人看的）
            period_start    TEXT,                 -- '2026-11-12'
            period_end      TEXT,                 -- '2026-11-26'，进行中为 NULL
            period_start_full TEXT,               -- 完整时间串
            period_end_full   TEXT,
            processing_status TEXT DEFAULT '',    -- Closed / Open
            processing_status_str TEXT DEFAULT '',-- 已结算 / 未结算
            -- ===== 亚马逊账单字段 =====
            beginning_balance REAL DEFAULT 0,
            gross_sales     REAL    DEFAULT 0,   -- accountIncome 本期销售额
            refunds         REAL    DEFAULT 0,   -- accountRefund
            expenditure     REAL    DEFAULT 0,   -- accountExpenditure（负数）
            net_income      REAL    DEFAULT 0,   -- income + refund + expenditure（不含期初）
            reserve_amount  REAL,                -- 预留金额（推算：期初 + 净收入 − 应转账）
            reserve_is_derived INTEGER DEFAULT 1,
            transfer_amount REAL    DEFAULT 0,   -- 本期应转账
            ending_balance  REAL    DEFAULT 0,
            transfer_status_str TEXT DEFAULT '', -- 转账成功 / 未转账
            transfer_date   TEXT,                -- 实际转账日期 '2026-11-27'
            transfer_date_full TEXT,
            -- ===== 出纳对账（手动）=====
            actual_rate     REAL,                -- 实际结汇汇率
            actual_rmb      REAL,                -- 实际到账人民币
            reconcile_status TEXT   DEFAULT 'pending', -- pending/matched/diff
            remark          TEXT    DEFAULT '',
            -- ===== 状态 =====
            sync_status     TEXT    DEFAULT 'pending',
            sync_error      TEXT    DEFAULT '',
            raw_json        TEXT,
            synced_at       TEXT,
            created_at      TEXT    NOT NULL,
            updated_at      TEXT    NOT NULL,
            UNIQUE(shop_id, settlement_id)
        );
        CREATE INDEX IF NOT EXISTS idx_settle_rec_period
            ON settlement_reconciliations(period_start);
        CREATE INDEX IF NOT EXISTS idx_settle_rec_transfer
            ON settlement_reconciliations(transfer_date);

        -- v2.20：品类库（按品类批量投放用）。
        -- 一行 = 一个可保存的品类规则：中文品名命中 / 日文原标题命中 / 排除词。
        -- 词表就存逗号分隔的原文，解析交给 core/product_category.parse_terms，
        -- 这样页面上改词不用改表结构。
        CREATE TABLE IF NOT EXISTS product_categories (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            name             TEXT NOT NULL UNIQUE,
            zh_keywords      TEXT NOT NULL DEFAULT '',
            ja_keywords      TEXT NOT NULL DEFAULT '',
            exclude_keywords TEXT NOT NULL DEFAULT '',
            default_keyword  TEXT NOT NULL DEFAULT '',
            created_at       TEXT NOT NULL,
            updated_at       TEXT NOT NULL DEFAULT ''
        );

        -- v2.28：出单驱动·手动类目投放的本地出单缓存。
        -- 按「店铺 + 闭区间」持久化父 SKU / 子 SKU 出单数据，默认读本地，
        -- 只有用户点「手动更新出单数据」才重新拉赛狐覆盖。
        CREATE TABLE IF NOT EXISTS category_sales_cache (
            shop_id      TEXT NOT NULL,
            start_date   TEXT NOT NULL,
            end_date     TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            updated_at   TEXT NOT NULL,
            PRIMARY KEY (shop_id, start_date, end_date)
        );
        CREATE INDEX IF NOT EXISTS idx_cat_sales_shop
            ON category_sales_cache(shop_id, updated_at);
        """
    )
    # v2.4：多赛狐账号。店铺归属于哪个账号，用于前端分组和同步范围校验。
    _ensure_column(conn, "shops", "account_id", "TEXT NOT NULL DEFAULT ''")
    # v2.8：店铺自定义名。赛狐原名往往带 -JP 后缀且顺序杂乱，
    # 允许人工起名，所有下拉框按这个名字排序显示。
    _ensure_column(conn, "shops", "alias", "TEXT NOT NULL DEFAULT ''")
    _seed_finance_tax_formula(conn)
    _seed_product_categories(conn)
    conn.commit()


#: 内置品类预设。只有「矮桌」一个 —— 这是 v2.20 的起点，其余品类让用户自己
#: 在页面上按同样的格式加。词表来自实测：日文标题里 ローテーブル 219 个父体、
#: 座卓 141、ちゃぶ台 134，而中文品名里「矮桌」163 个父体，两条线互补。
#: 排除词只放「明显不是桌子」的：カバー/クロス（桌布）、チェア/椅子（椅）、
#: 作業台/調理台（厨房台）、ガーデン/屋外（户外）。别放「収納」「脚」——
#: 収納付きテーブル、折りたたみ脚 都还是桌子，误杀比漏杀更难发现。
DEFAULT_CATEGORY_PRESETS = [
    {
        "name": "矮桌",
        "zh_keywords": "矮桌,茶几,边几,折叠桌,咖啡桌,榻榻米桌",
        "ja_keywords": (
            "ローテーブル,ローテブル,ちゃぶ台,座卓,センターテーブル,"
            "コーヒーテーブル,ラウンドテーブル,ミニテーブル,"
            "折りたたみテーブル,低いテーブル"
        ),
        "exclude_keywords": (
            "カバー,クロス,チェア,椅子,イス,作業台,調理台,ガーデン,屋外,"
            "ベッド,布団,マット,ラック,スタンド,ソファ"
        ),
        "default_keyword": "ちゃぶ台",
    },
]


def _seed_product_categories(conn: sqlite3.Connection) -> None:
    """写入内置品类预设（幂等：同名已存在就跳过，不覆盖用户改过的规则）。"""
    now = datetime.now().isoformat(timespec="seconds")
    for preset in DEFAULT_CATEGORY_PRESETS:
        conn.execute(
            """
            INSERT INTO product_categories
                (name, zh_keywords, ja_keywords, exclude_keywords,
                 default_keyword, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO NOTHING
            """,
            (
                preset["name"], preset["zh_keywords"], preset["ja_keywords"],
                preset["exclude_keywords"], preset["default_keyword"], now, now,
            ),
        )


#: 默认「税局申报额」口径。亚马逊后台「收入合计 + 税金 - 支出合计」，
#: 各站点行项目不同，允许在页面上按站点改（见 core/finance.py 的表达式解析）。
DEFAULT_TAX_FORMULA = "gross_sales + tax_amount - expense_total"


def _seed_finance_tax_formula(conn: sqlite3.Connection) -> None:
    """写入默认税局口径（幂等：已有配置不动）。"""
    conn.execute(
        """
        INSERT INTO finance_tax_formula
            (marketplace, name, expression, note, updated_at)
        VALUES ('default', '默认（收入 + 税金 - 支出）', ?, ?, ?)
        ON CONFLICT(marketplace) DO NOTHING
        """,
        (DEFAULT_TAX_FORMULA, "各站点通用；日本站如需单列ポイント費用请另配", 
         datetime.now().isoformat(timespec="seconds")),
    )


def _ensure_column(
    conn: sqlite3.Connection, table: str, column: str, ddl: str
) -> None:
    """幂等加列（老库升级用，SQLite 不支持 ADD COLUMN IF NOT EXISTS）。"""
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


# ---------------------------------------------------------------------------
# shops 表操作
# ---------------------------------------------------------------------------
def upsert_shop(
    shop_id: str,
    shop_name: str = "",
    marketplace: str = "A1VC38T7YXB528",
    account_id: str = "",
) -> None:
    """插入或更新店铺记录。

    ``account_id`` 为空时保留原有归属，避免单店同步把账号信息抹掉。
    """
    conn = get_conn()
    now = datetime.now().isoformat()
    conn.execute(
        """
        INSERT INTO shops (shop_id, shop_name, marketplace, account_id, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(shop_id) DO UPDATE SET
            shop_name   = excluded.shop_name,
            marketplace = excluded.marketplace,
            account_id  = CASE
                WHEN excluded.account_id != '' THEN excluded.account_id
                ELSE shops.account_id
            END
        """,
        (shop_id, shop_name, marketplace, account_id, now),
    )
    conn.commit()


def update_shop_sync_time(shop_id: str, sync_type: str = "product") -> None:
    """更新店铺的最后同步时间。"""
    conn = get_conn()
    now = datetime.now().isoformat()
    col = "last_product_sync" if sync_type == "product" else "last_search_sync"
    conn.execute(f"UPDATE shops SET {col} = ? WHERE shop_id = ?", (now, shop_id))
    conn.commit()


def list_shops(account_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """返回已注册的店铺；给了 ``account_id`` 只返回该账号名下的。

    排序：优先按人工起的名字（``alias``），没起名的按赛狐原名。
    SQLite 对中文按 UTF-8 字节排序，前端还会用 localeCompare 再排一次，
    这里只保证「同一批数据每次返回顺序稳定」。
    """
    conn = get_conn()
    order = "ORDER BY COALESCE(NULLIF(alias, ''), shop_name), shop_id"
    if account_id:
        rows = conn.execute(
            f"SELECT * FROM shops WHERE account_id = ? {order}",
            (account_id,),
        ).fetchall()
    else:
        rows = conn.execute(f"SELECT * FROM shops {order}").fetchall()
    return [dict(r) for r in rows]


def set_shop_alias(shop_id: str, alias: str) -> None:
    """给店铺设置自定义名；传空串表示恢复赛狐原名。"""
    conn = get_conn()
    conn.execute(
        "UPDATE shops SET alias = ? WHERE shop_id = ?",
        ((alias or "").strip(), shop_id),
    )
    conn.commit()


def get_shop(shop_id: str) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    row = conn.execute("SELECT * FROM shops WHERE shop_id = ?", (shop_id,)).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# products 表操作
# ---------------------------------------------------------------------------
def product_exists(shop_id: str, msku: str, asin: str) -> bool:
    """检查商品是否已存在于本地数据库。"""
    conn = get_conn()
    row = conn.execute(
        "SELECT 1 FROM products WHERE shop_id=? AND msku=? AND asin=? LIMIT 1",
        (shop_id, msku, asin),
    ).fetchone()
    return row is not None


def insert_product(
    shop_id: str,
    shop_name: str,
    item_type: str = "",
    parent_asin: str = "",
    asin: str = "",
    msku: str = "",
    sku: str = "",
    parent_sku: str = "",
    raw_title: str = "",
    clean_zh_name: str = "",
    price: float = 0.0,
    image_url: str = "",
    online_status: str = "",
) -> bool:
    """插入商品（增量去重：已存在则跳过，返回 False）。

    关键：不覆盖用户已微调过的中文品名。只有全新商品才入库。
    """
    if product_exists(shop_id, msku, asin):
        return False

    conn = get_conn()
    now = datetime.now().isoformat()
    conn.execute(
        """
        INSERT OR IGNORE INTO products
            (shop_id, shop_name, item_type, parent_asin, asin, msku, sku,
             parent_sku, raw_title, clean_zh_name, price, image_url,
             online_status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            shop_id, shop_name, item_type, parent_asin, asin, msku, sku,
            parent_sku, raw_title, clean_zh_name, price, image_url,
            online_status, now,
        ),
    )
    conn.commit()
    return True


def get_products_by_shop(shop_id: str) -> List[Dict[str, Any]]:
    """获取指定店铺的全部商品。"""
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM products WHERE shop_id=? ORDER BY parent_sku, asin",
        (shop_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def update_clean_zh_names(shop_id: str, mapping: Dict[str, str]) -> int:
    """按父 SKU 批量改商品的中文品名，返回实际更新的行数。

    词库补了新词之后要顺手把库里已经存下的品名刷新掉，否则界面还是旧名字 ——
    ``insert_product`` 是「已存在就跳过」，不会覆盖用户已经看惯的名字，所以
    刷新只能走这里。一个父体下所有子体一起改，保持品名一致。
    """
    if not mapping:
        return 0
    conn = get_conn()
    changed = 0
    for parent_sku, zh in mapping.items():
        name = str(zh or "").strip()
        if not parent_sku or not name:
            continue
        cur = conn.execute(
            "UPDATE products SET clean_zh_name=? WHERE shop_id=? AND parent_sku=?",
            (name, shop_id, str(parent_sku)),
        )
        changed += cur.rowcount or 0
    conn.commit()
    return changed


def get_products_grouped_by_parent(shop_id: str) -> List[Dict[str, Any]]:
    """按父 SKU 聚合商品（父体 + 子体列表），供自动广告模块使用。"""
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM products WHERE shop_id=? ORDER BY parent_sku, asin",
        (shop_id,),
    ).fetchall()

    groups: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        r = dict(r)
        pkey = r.get("parent_sku") or r.get("asin") or r.get("msku", "")
        if pkey not in groups:
            groups[pkey] = {
                "parent_sku": pkey,
                "product_name": r.get("clean_zh_name") or r.get("raw_title") or "商品",
                "raw_name": r.get("raw_title") or "",
                "image_url": r.get("image_url") or "",
                "children": [],
                "prices": [],
            }
        child = {
            "msku": r.get("msku") or r.get("sku") or "",
            "asin": r.get("asin") or "",
            "price": r.get("price") or 0.0,
        }
        groups[pkey]["children"].append(child)
        if child["price"] > 0:
            groups[pkey]["prices"].append(child["price"])
        # 取更干净的品名
        raw = r.get("raw_title") or ""
        if raw and (not groups[pkey]["raw_name"] or len(raw) < len(groups[pkey]["raw_name"])):
            groups[pkey]["raw_name"] = raw

    return list(groups.values())


def get_parent_sku_map(shop_id: str) -> Dict[str, List[str]]:
    """返回 ``{父SKU: [子体 MSKU, ...]}``。

    用途：判断「这个父体是否已经在广告里」——广告商品行给的是 MSKU，
    得先知道每个 MSKU 归属哪个父体。
    """
    conn = get_conn()
    rows = conn.execute(
        "SELECT parent_sku, msku, sku FROM products WHERE shop_id=?", (shop_id,)
    ).fetchall()
    out: Dict[str, List[str]] = {}
    for r in rows:
        parent = str(r["parent_sku"] or "").strip()
        if not parent:
            continue
        bucket = out.setdefault(parent, [])
        for val in (r["msku"], r["sku"]):
            sku = str(val or "").strip()
            if sku and sku not in bucket:
                bucket.append(sku)
    return out


def get_parent_asin_map(shop_id: str) -> Dict[str, str]:
    """返回 ``{父ASIN: 父SKU}``（v2.14）。

    用途：赛狐「产品分析」报表是**父 ASIN 维度**的，而工作台表格是按
    **父 SKU** 铺的，两者必须靠这张映射表对齐。

    同一个父 ASIN 在库里可能对应多个 parent_sku（历史脏数据），
    取出现次数最多的那个，保证映射稳定。
    """
    conn = get_conn()
    rows = conn.execute(
        "SELECT parent_asin, parent_sku, COUNT(*) AS n FROM products "
        "WHERE shop_id=? AND parent_asin<>'' AND parent_sku<>'' "
        "GROUP BY parent_asin, parent_sku ORDER BY n DESC",
        (shop_id,),
    ).fetchall()
    out: Dict[str, str] = {}
    for r in rows:
        asin = str(r["parent_asin"] or "").strip().upper()
        sku = str(r["parent_sku"] or "").strip()
        if asin and sku:
            out.setdefault(asin, sku)   # 已按出现次数降序，首个即最优
    return out


def get_child_asin_map(shop_id: str) -> Dict[str, str]:
    """返回 ``{子ASIN: 父SKU}``（v2.14.2）。

    用途：赛狐**订单**里的明细行给的是**子 ASIN**（``orderItemVoList[].asin``），
    而工作台是按父 SKU 铺的。用 ``get_parent_asin_map``（父 ASIN 维度）去查
    会一条都命中不了 —— 这是「订单明明有，出单量却是 0」的直接原因。

    同一个子 ASIN 理论上只属于一个父体；历史脏数据里若出现多个，
    取出现次数最多的那个。
    """
    conn = get_conn()
    rows = conn.execute(
        "SELECT asin, parent_sku, COUNT(*) AS n FROM products "
        "WHERE shop_id=? AND asin<>'' AND parent_sku<>'' "
        "GROUP BY asin, parent_sku ORDER BY n DESC",
        (shop_id,),
    ).fetchall()
    out: Dict[str, str] = {}
    for r in rows:
        asin = str(r["asin"] or "").strip().upper()
        sku = str(r["parent_sku"] or "").strip()
        if asin and sku:
            out.setdefault(asin, sku)
    return out


def get_msku_sku_map(shop_id: str) -> Dict[str, str]:
    """返回 ``{MSKU/SKU: 父SKU}``（v2.14.2）。

    用途：订单明细里的 ``sellerSku`` 是最稳的归属依据 —— 商品重新上架、
    父 ASIN 换了、子 ASIN 下架，只要 SKU 命名没变就能归到同一个父体。
    """
    conn = get_conn()
    rows = conn.execute(
        "SELECT msku, sku, parent_sku FROM products "
        "WHERE shop_id=? AND parent_sku<>''", (shop_id,)
    ).fetchall()
    out: Dict[str, str] = {}
    for r in rows:
        parent = str(r["parent_sku"] or "").strip()
        for key in (r["msku"], r["sku"]):
            k = str(key or "").strip().upper()
            if k and parent:
                out.setdefault(k, parent)
    return out


def count_products(shop_id: str) -> int:
    conn = get_conn()
    row = conn.execute(
        "SELECT COUNT(*) as cnt FROM products WHERE shop_id=?", (shop_id,)
    ).fetchone()
    return row["cnt"] if row else 0


# ---------------------------------------------------------------------------
# ad_search_terms_daily 表操作
# ---------------------------------------------------------------------------
def insert_search_term(row: Dict[str, Any]) -> bool:
    """写入一条搜索词数据。

    同「日期+店铺+搜索词+活动+匹配类型」已存在时**更新指标**（赛狐会回溯修正
    历史报表，重新同步必须能覆盖旧值），否则插入。返回是否实际写入了行，
    供同步结果给出真实的入库条数。
    """
    conn = get_conn()
    now = datetime.now().isoformat()

    # 数值安全转换
    def _to_int(v: Any, default: int = 0) -> int:
        try:
            return int(float(v)) if v is not None else default
        except (TypeError, ValueError):
            return default

    def _to_float(v: Any, default: float = 0.0) -> float:
        try:
            return float(v) if v is not None else default
        except (TypeError, ValueError):
            return default

    cur = conn.execute(
        """
        INSERT INTO ad_search_terms_daily
            (report_date, shop_id, shop_name, campaign_id, campaign_name,
             group_id, group_name, search_term, match_type,
             impressions, clicks, ctr, ad_cost, cpc,
             ad_orders, ad_sales, cvr, acos, roas, suggested_bid,
             asin, msku, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(report_date, shop_id, search_term, campaign_id, match_type)
        DO UPDATE SET
            shop_name=excluded.shop_name, campaign_name=excluded.campaign_name,
            group_id=excluded.group_id, group_name=excluded.group_name,
            impressions=excluded.impressions, clicks=excluded.clicks, ctr=excluded.ctr,
            ad_cost=excluded.ad_cost, cpc=excluded.cpc,
            ad_orders=excluded.ad_orders, ad_sales=excluded.ad_sales,
            cvr=excluded.cvr, acos=excluded.acos, roas=excluded.roas,
            suggested_bid=excluded.suggested_bid,
            asin=excluded.asin, msku=excluded.msku, created_at=excluded.created_at
        """,
        (
            row.get("report_date", ""),
            row.get("shop_id", ""),
            row.get("shop_name", ""),
            row.get("campaign_id", ""),
            row.get("campaign_name", ""),
            row.get("group_id", ""),
            row.get("group_name", ""),
            row.get("search_term", ""),
            row.get("match_type", ""),
            _to_int(row.get("impressions")),
            _to_int(row.get("clicks")),
            _to_float(row.get("ctr")),
            _to_float(row.get("ad_cost")),
            _to_float(row.get("cpc")),
            _to_int(row.get("ad_orders")),
            _to_float(row.get("ad_sales")),
            _to_float(row.get("cvr")),
            _to_float(row.get("acos")),
            _to_float(row.get("roas")),
            _to_float(row.get("suggested_bid")),
            row.get("asin", ""),
            row.get("msku", ""),
            now,
        ),
    )
    conn.commit()
    return cur.rowcount > 0


def insert_search_terms_batch(rows: List[Dict[str, Any]]) -> int:
    """批量写入搜索词数据，返回实际写入/更新的条数。"""
    count = 0
    for r in rows:
        if insert_search_term(r):
            count += 1
    return count


# ---------------------------------------------------------------------------
# ASIN 补全（v2.12）
#
# 搜索词行本身不带商品标识，ASIN/MSKU 是靠「活动 → 广告产品」映射补上去的。
# 映射那次请求一旦失败（限流 / 超时 / 权限抖动），行照样会入库，只是 asin 为空。
# 后果很隐蔽：手动广告「按行 ASIN」模式判定无 ASIN → 导出/直推按钮直接变灰。
# 所以补全要能独立跑：只查缺 ASIN 的活动，不重拉指标。
# ---------------------------------------------------------------------------
def campaigns_missing_asin(shop_id: str, report_date: str) -> List[str]:
    """某店某天里 ASIN 为空的行，涉及哪些活动（用于定向补映射）。"""
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT DISTINCT campaign_id FROM ad_search_terms_daily
        WHERE shop_id = ? AND report_date = ?
          AND (asin IS NULL OR asin = '')
          AND campaign_id <> ''
        """,
        (shop_id, report_date),
    ).fetchall()
    return [r["campaign_id"] for r in rows]


def campaign_names_missing_asin(shop_id: str, report_date: str) -> Dict[str, str]:
    """``{campaign_id: campaign_name}``，只含 ASIN 为空的行。

    用途：「活动 → 广告商品」接口挂掉时，用活动名反查父 SKU 来兜底补 ASIN。
    """
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT campaign_id, MAX(campaign_name) AS campaign_name
          FROM ad_search_terms_daily
         WHERE shop_id = ? AND report_date = ?
           AND (asin IS NULL OR asin = '')
           AND campaign_id <> ''
         GROUP BY campaign_id
        """,
        (shop_id, report_date),
    ).fetchall()
    return {r["campaign_id"]: (r["campaign_name"] or "") for r in rows}


def count_missing_asin(shop_id: str, report_date: str) -> int:
    """某店某天 ASIN 为空的行数。"""
    conn = get_conn()
    row = conn.execute(
        """
        SELECT COUNT(*) AS n FROM ad_search_terms_daily
        WHERE shop_id = ? AND report_date = ?
          AND (asin IS NULL OR asin = '')
        """,
        (shop_id, report_date),
    ).fetchone()
    return int(row["n"] or 0) if row else 0


def fill_asin_by_campaign(
    shop_id: str,
    report_date: str,
    asin_map: Dict[str, Dict[str, str]],
) -> int:
    """按活动把 ASIN / MSKU 补到空行上，返回更新行数。

    ``asin_map``：``{campaign_id: {"asin": "B0...", "msku": "xxx"}}``。
    只动 asin 为空的行 —— 已有值（哪怕和映射不一致）不覆盖，
    因为那可能是搜索词报表自带的、更精确的成交商品。
    """
    if not asin_map:
        return 0
    conn = get_conn()
    updated = 0
    for cid, info in asin_map.items():
        asin = (info.get("asin") or "").strip()
        if not asin:
            continue
        cur = conn.execute(
            """
            UPDATE ad_search_terms_daily
               SET asin = ?, msku = ?
             WHERE shop_id = ? AND report_date = ? AND campaign_id = ?
               AND (asin IS NULL OR asin = '')
            """,
            (asin, (info.get("msku") or "").strip(), shop_id, report_date, cid),
        )
        updated += max(0, cur.rowcount)
    conn.commit()
    return updated


def _num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def insert_search_asin(row: Dict[str, Any]) -> bool:
    """插入一条「投放产生 ASIN」维度数据（INSERT OR IGNORE 去重）。"""
    conn = get_conn()
    now = datetime.now().isoformat()
    cur = conn.execute(
        """
        INSERT INTO ad_search_asin_daily
            (report_date, shop_id, shop_name, campaign_id, campaign_name,
             group_id, group_name, target_asin, targeting_expression,
             targeting_type, match_type, impressions, clicks, ctr, ad_cost, cpc,
             ad_orders, ad_sales, cvr, acos, roas, suggested_bid,
             price, asin_rating, rating_count, asin, msku, created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(report_date, shop_id, target_asin, campaign_id, targeting_expression)
        DO UPDATE SET
            shop_name=excluded.shop_name, campaign_name=excluded.campaign_name,
            group_id=excluded.group_id, group_name=excluded.group_name,
            targeting_type=excluded.targeting_type, match_type=excluded.match_type,
            impressions=excluded.impressions, clicks=excluded.clicks, ctr=excluded.ctr,
            ad_cost=excluded.ad_cost, cpc=excluded.cpc,
            ad_orders=excluded.ad_orders, ad_sales=excluded.ad_sales,
            cvr=excluded.cvr, acos=excluded.acos, roas=excluded.roas,
            suggested_bid=excluded.suggested_bid, price=excluded.price,
            asin_rating=excluded.asin_rating, rating_count=excluded.rating_count,
            asin=excluded.asin, msku=excluded.msku, created_at=excluded.created_at
        """,
        (
            row.get("report_date", ""), row.get("shop_id", ""), row.get("shop_name", ""),
            row.get("campaign_id", ""), row.get("campaign_name", ""),
            row.get("group_id", ""), row.get("group_name", ""),
            str(row.get("target_asin") or "").strip().upper(),
            row.get("targeting_expression", ""), row.get("targeting_type", ""),
            row.get("match_type", ""),
            int(_num(row.get("impressions"))), int(_num(row.get("clicks"))),
            _num(row.get("ctr")), _num(row.get("ad_cost")), _num(row.get("cpc")),
            int(_num(row.get("ad_orders"))), _num(row.get("ad_sales")),
            _num(row.get("cvr")), _num(row.get("acos")), _num(row.get("roas")),
            _num(row.get("suggested_bid")), _num(row.get("price")),
            _num(row.get("asin_rating")), int(_num(row.get("rating_count"))),
            row.get("asin", ""), row.get("msku", ""), now,
        ),
    )
    conn.commit()
    return cur.rowcount > 0


def insert_search_asins_batch(rows: List[Dict[str, Any]]) -> int:
    return sum(1 for r in rows if insert_search_asin(r))


def _attach_order_dates(
    rows: List[Dict[str, Any]],
    table: str,
    key_col: str,
    shop_id: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
) -> List[Dict[str, Any]]:
    """给每行补上「出单时间」：同店铺+同词/ASIN+同活动在查询区间内所有出单日期。

    赛狐的区间报表把 10 天出单汇总成一行，本地库是按天存的，
    没有这个字段就无法看出「到底哪几天出的单」，也无法和赛狐核对。
    """
    if not rows:
        return rows
    conn = get_conn()
    sql = (
        f"SELECT shop_id, {key_col} AS k, campaign_id, "
        f"GROUP_CONCAT(DISTINCT report_date) AS ds "
        f"FROM {table} WHERE ad_orders >= 1"
    )
    params: List[Any] = []
    if shop_id:
        sql += " AND shop_id = ?"
        params.append(shop_id)
    if start_date:
        sql += " AND report_date >= ?"
        params.append(start_date)
    if end_date:
        sql += " AND report_date <= ?"
        params.append(end_date)
    sql += " GROUP BY shop_id, k, campaign_id"
    mapping = {
        (str(x["shop_id"]), str(x["k"] or ""), str(x["campaign_id"] or "")): (x["ds"] or "")
        for x in conn.execute(sql, params).fetchall()
    }
    for r in rows:
        ds = mapping.get(
            (str(r.get("shop_id") or ""), str(r.get("search_term") or ""),
             str(r.get("campaign_id") or "")), ""
        )
        dates = sorted(d for d in ds.split(",") if d)
        r["order_dates"] = "、".join(d[5:] for d in dates)   # 11-07、11-09
        r["order_date"] = dates[-1] if dates else (r.get("report_date") or "")
    return rows


# ---------------------------------------------------------------------------
# 区间聚合查询（v2.3）
#
# 赛狐的「广告搜索词 / 投放产生 ASIN」页面给的是**区间汇总一行**，而本地库按天存。
# 直接把按天明细丢给前端，同一词会散成多行，用户拿去和赛狐核对时必然对不上。
# 这里按「店铺 + 活动 + 广告组 + 词/ASIN + 匹配类型」在所选日期区间内求和，
# 并用 HAVING SUM(ad_orders) >= 1 复现赛狐「有成交」的区间口径。
# ---------------------------------------------------------------------------
def _f(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _agg_filters(
    shop_id: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
    keyword: str,
    like_cols: List[str],
):
    clauses: List[str] = []
    params: List[Any] = []
    if shop_id:
        clauses.append("shop_id = ?")
        params.append(shop_id)
    if start_date:
        clauses.append("report_date >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("report_date <= ?")
        params.append(end_date)
    if keyword:
        clauses.append("(" + " OR ".join(f"{c} LIKE ?" for c in like_cols) + ")")
        params.extend([f"%{keyword}%"] * len(like_cols))
    return (" AND ".join(clauses) or "1=1"), params


def _agg_finish(rows: List[Dict[str, Any]]) -> None:
    """按赛狐口径重算聚合后的 CPC / CVR / ACOS / ROAS。"""
    for r in rows:
        clicks = _f(r.get("clicks"))
        cost = _f(r.get("ad_cost"))
        orders = _f(r.get("ad_orders"))
        sales = _f(r.get("ad_sales"))
        r["cpc"] = round(cost / clicks, 2) if clicks else 0.0
        r["cvr"] = round(orders / clicks * 100, 2) if clicks else 0.0
        r["acos"] = round(cost / sales * 100, 2) if sales else 0.0
        r["roas"] = round(sales / cost, 2) if cost else 0.0


def _agg_sort(
    rows: List[Dict[str, Any]], order_by: str, order_desc: bool, limit: int
) -> List[Dict[str, Any]]:
    text_keys = {"search_term", "report_date", "campaign_name", "shop_name"}
    numeric_keys = {
        "ad_orders", "ad_cost", "ad_sales", "clicks", "impressions",
        "acos", "cvr", "cpc", "roas", "suggested_bid", "price",
    }
    if order_by in text_keys:
        rows.sort(key=lambda r: str(r.get(order_by) or ""), reverse=order_desc)
    else:
        key = order_by if order_by in numeric_keys else "ad_orders"
        rows.sort(key=lambda r: _f(r.get(key)), reverse=order_desc)
    return rows[:max(0, int(limit or 0))]


def _agg_dimension(dimension: str) -> Dict[str, str]:
    if dimension == "asin":
        return {
            "table": "ad_search_asin_daily",
            "keys": "target_asin AS search_term, target_asin AS target_asin",
            "group": "shop_id, campaign_id, group_id, target_asin, targeting_expression",
            "extra": (
                "MAX(targeting_expression) AS targeting_expression, "
                "MAX(targeting_type) AS targeting_type, "
                "MAX(match_type) AS match_type, MAX(price) AS price, "
                "MAX(asin) AS asin, MAX(msku) AS msku, "
                "MAX(suggested_bid) AS suggested_bid"
            ),
            "like": "target_asin, campaign_name, msku",
            "attach_key": "target_asin",
        }
    return {
        "table": "ad_search_terms_daily",
        "keys": "search_term",
        "group": "shop_id, campaign_id, group_id, search_term, match_type",
        "extra": (
            "MAX(match_type) AS match_type, MAX(asin) AS asin, "
            "MAX(msku) AS msku, MAX(suggested_bid) AS suggested_bid, "
            "MAX(cpc) AS original_cpc"
        ),
        "like": "search_term, campaign_name, msku",
        "attach_key": "search_term",
    }


def _agg_query(
    dimension: str,
    shop_id: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
    only_orders: bool,
    keyword: str,
    order_by: str,
    order_desc: bool,
    limit: int,
) -> List[Dict[str, Any]]:
    cfg = _agg_dimension(dimension)
    conn = get_conn()
    where, params = _agg_filters(
        shop_id, start_date, end_date, keyword, cfg["like"].split(", ")
    )
    sql = (
        "SELECT shop_id, MAX(shop_name) AS shop_name, "
        "campaign_id, MAX(campaign_name) AS campaign_name, "
        "group_id, MAX(group_name) AS group_name, "
        f"{cfg['keys']}, {cfg['extra']}, "
        "SUM(impressions) AS impressions, SUM(clicks) AS clicks, "
        "SUM(ad_cost) AS ad_cost, SUM(ad_orders) AS ad_orders, "
        "SUM(ad_sales) AS ad_sales, MIN(report_date) AS report_date, "
        f"'{dimension}' AS dimension "
        f"FROM {cfg['table']} WHERE {where} GROUP BY {cfg['group']}"
    )
    if only_orders:
        # 区间累计有成交，而不是「某一天有成交」——与赛狐「有成交」筛选项一致
        sql += " HAVING SUM(ad_orders) >= 1"
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    _agg_finish(rows)
    rows = _agg_sort(rows, order_by, order_desc, limit)
    return _attach_order_dates(
        rows, cfg["table"], cfg["attach_key"], shop_id, start_date, end_date
    )


def _agg_count(
    dimension: str,
    shop_id: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
    only_orders: bool,
) -> int:
    cfg = _agg_dimension(dimension)
    conn = get_conn()
    where, params = _agg_filters(
        shop_id, start_date, end_date, "", cfg["like"].split(", ")
    )
    sql = (
        f"SELECT COUNT(*) AS cnt FROM (SELECT 1 FROM {cfg['table']} "
        f"WHERE {where} GROUP BY {cfg['group']}"
    )
    if only_orders:
        sql += " HAVING SUM(ad_orders) >= 1"
    sql += ")"
    row = conn.execute(sql, params).fetchone()
    return int(row["cnt"]) if row else 0


def query_search_asins(
    shop_id: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    only_orders: bool = True,
    keyword: str = "",
    order_by: str = "ad_orders",
    order_desc: bool = True,
    limit: int = 500,
) -> List[Dict[str, Any]]:
    """查询「投放产生 ASIN」维度，输出字段与搜索词维度保持一致，前端可复用同一张表。"""
    conn = get_conn()
    sql = (
        "SELECT id, report_date, shop_id, shop_name, campaign_id, campaign_name, "
        "target_asin AS search_term, target_asin AS target_asin, "
        "targeting_expression, targeting_type, match_type, "
        "impressions, clicks, ad_cost, cpc, ad_orders, ad_sales, acos, cvr, "
        "suggested_bid, price, asin, msku, 'asin' AS dimension "
        "FROM ad_search_asin_daily WHERE 1=1"
    )
    params: List[Any] = []
    if shop_id:
        sql += " AND shop_id = ?"
        params.append(shop_id)
    if start_date:
        sql += " AND report_date >= ?"
        params.append(start_date)
    if end_date:
        sql += " AND report_date <= ?"
        params.append(end_date)
    if only_orders:
        sql += " AND ad_orders >= 1"
    if keyword:
        sql += " AND (target_asin LIKE ? OR campaign_name LIKE ? OR msku LIKE ?)"
        kw = f"%{keyword}%"
        params.extend([kw, kw, kw])
    allowed = {
        "ad_orders", "ad_cost", "ad_sales", "clicks", "impressions",
        "acos", "cvr", "cpc", "suggested_bid", "search_term", "report_date", "price",
    }
    if order_by not in allowed:
        order_by = "ad_orders"
    sql += f" ORDER BY {order_by} {'DESC' if order_desc else 'ASC'} LIMIT {limit}"
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    return _attach_order_dates(
        rows, "ad_search_asin_daily", "target_asin", shop_id, start_date, end_date
    )


def count_search_asins(
    shop_id: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    only_orders: bool = True,
) -> int:
    conn = get_conn()
    sql = "SELECT COUNT(*) AS cnt FROM ad_search_asin_daily WHERE 1=1"
    params: List[Any] = []
    if shop_id:
        sql += " AND shop_id = ?"
        params.append(shop_id)
    if start_date:
        sql += " AND report_date >= ?"
        params.append(start_date)
    if end_date:
        sql += " AND report_date <= ?"
        params.append(end_date)
    if only_orders:
        sql += " AND ad_orders >= 1"
    return conn.execute(sql, params).fetchone()["cnt"]


def query_search_terms(
    shop_id: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    only_orders: bool = True,
    keyword: str = "",
    order_by: str = "ad_orders",
    order_desc: bool = True,
    limit: int = 500,
    dimension: str = "keyword",
    aggregate: bool = False,
) -> List[Dict[str, Any]]:
    """多维筛选搜索词数据。

    - ``dimension='asin'`` 改查「投放产生 ASIN」维度；
    - ``aggregate=True`` 把查询区间内的按天明细汇总成一行（对齐赛狐区间报表）。
    """
    if aggregate:
        return _agg_query(
            dimension, shop_id, start_date, end_date, only_orders,
            keyword, order_by, order_desc, limit,
        )
    if dimension == "asin":
        return query_search_asins(
            shop_id, start_date, end_date, only_orders, keyword, order_by, order_desc, limit
        )
    conn = get_conn()
    sql = "SELECT *, 'keyword' AS dimension FROM ad_search_terms_daily WHERE 1=1"
    params: List[Any] = []

    if shop_id:
        sql += " AND shop_id = ?"
        params.append(shop_id)
    if start_date:
        sql += " AND report_date >= ?"
        params.append(start_date)
    if end_date:
        sql += " AND report_date <= ?"
        params.append(end_date)
    if only_orders:
        sql += " AND ad_orders >= 1"
    if keyword:
        sql += " AND (search_term LIKE ? OR campaign_name LIKE ? OR msku LIKE ?)"
        kw = f"%{keyword}%"
        params.extend([kw, kw, kw])

    # 安全排序
    allowed_sort = {
        "ad_orders", "ad_cost", "ad_sales", "clicks", "impressions",
        "acos", "cvr", "cpc", "suggested_bid", "search_term", "report_date",
    }
    if order_by not in allowed_sort:
        order_by = "ad_orders"
    sql += f" ORDER BY {order_by} {'DESC' if order_desc else 'ASC'}"
    sql += f" LIMIT {limit}"

    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    return _attach_order_dates(
        rows, "ad_search_terms_daily", "search_term", shop_id, start_date, end_date
    )


def count_rows_for_date(shop_id: str, report_date: str) -> Dict[str, int]:
    """某店铺某一天已入库的行数（关键词 / 投放 ASIN 两个维度）。

    用途：手动广告页「查询并同步」时只补本地没有的日期，已同步过的直接跳过，
    避免每次查询都把整个区间重新拉一遍。
    """
    conn = get_conn()
    kw = conn.execute(
        "SELECT COUNT(*) AS c FROM ad_search_terms_daily"
        " WHERE shop_id = ? AND report_date = ?",
        (shop_id, report_date),
    ).fetchone()
    asin = conn.execute(
        "SELECT COUNT(*) AS c FROM ad_search_asin_daily"
        " WHERE shop_id = ? AND report_date = ?",
        (shop_id, report_date),
    ).fetchone()
    kw_n = kw["c"] if kw else 0
    asin_n = asin["c"] if asin else 0
    return {"keyword": kw_n, "asin": asin_n, "total": kw_n + asin_n}


def count_search_terms(
    shop_id: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    only_orders: bool = True,
    dimension: str = "keyword",
    aggregate: bool = False,
) -> int:
    """统计搜索词总数（aggregate=True 时统计聚合后的行数）。"""
    if aggregate:
        return _agg_count(dimension, shop_id, start_date, end_date, only_orders)
    if dimension == "asin":
        return count_search_asins(shop_id, start_date, end_date, only_orders)
    conn = get_conn()
    sql = "SELECT COUNT(*) as cnt FROM ad_search_terms_daily WHERE 1=1"
    params: List[Any] = []
    if shop_id:
        sql += " AND shop_id = ?"
        params.append(shop_id)
    if start_date:
        sql += " AND report_date >= ?"
        params.append(start_date)
    if end_date:
        sql += " AND report_date <= ?"
        params.append(end_date)
    if only_orders:
        sql += " AND ad_orders >= 1"
    row = conn.execute(sql, params).fetchone()
    return row["cnt"] if row else 0


# ---------------------------------------------------------------------------
# 品类库（v2.20 按品类批量投放）
# ---------------------------------------------------------------------------
def list_product_categories() -> List[Dict[str, Any]]:
    """列出全部品类规则（按创建顺序，内置预设在最前）。"""
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM product_categories ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def get_product_category(cat_id: int) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM product_categories WHERE id=?", (cat_id,)
    ).fetchone()
    return dict(row) if row else None


def upsert_product_category(
    name: str,
    zh_keywords: str = "",
    ja_keywords: str = "",
    exclude_keywords: str = "",
    default_keyword: str = "",
    cat_id: Optional[int] = None,
) -> Dict[str, Any]:
    """新增或更新一个品类规则。

    同名时**覆盖**（用户点了「保存」就是要保存当前这套词）；
    传 ``cat_id`` 且改了名字时按 id 更新，避免改名后多出一条。
    """
    conn = get_conn()
    now = datetime.now().isoformat(timespec="seconds")
    name = (name or "").strip()
    if not name:
        raise ValueError("品类名称不能为空")

    if cat_id:
        conn.execute(
            """
            UPDATE product_categories SET
                name=?, zh_keywords=?, ja_keywords=?, exclude_keywords=?,
                default_keyword=?, updated_at=?
            WHERE id=?
            """,
            (name, zh_keywords, ja_keywords, exclude_keywords,
             default_keyword, now, int(cat_id)),
        )
    else:
        conn.execute(
            """
            INSERT INTO product_categories
                (name, zh_keywords, ja_keywords, exclude_keywords,
                 default_keyword, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                zh_keywords=excluded.zh_keywords,
                ja_keywords=excluded.ja_keywords,
                exclude_keywords=excluded.exclude_keywords,
                default_keyword=excluded.default_keyword,
                updated_at=excluded.updated_at
            """,
            (name, zh_keywords, ja_keywords, exclude_keywords,
             default_keyword, now, now),
        )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM product_categories WHERE name=?", (name,)
    ).fetchone()
    return dict(row) if row else {}


def delete_product_category(cat_id: int) -> bool:
    conn = get_conn()
    cur = conn.execute("DELETE FROM product_categories WHERE id=?", (int(cat_id),))
    conn.commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------------------
# 出单驱动·手动类目投放：本地出单缓存（v2.28）
# ---------------------------------------------------------------------------
def save_category_sales_cache(
    shop_id: str, start: str, end: str, payload: Dict[str, Any],
    updated_at: str = "",
) -> str:
    """写入 / 覆盖某店铺某区间的出单缓存，返回写入时间。"""
    now = updated_at or datetime.now().isoformat(timespec="seconds")
    conn = get_conn()
    conn.execute(
        """
        INSERT INTO category_sales_cache
            (shop_id, start_date, end_date, payload_json, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(shop_id, start_date, end_date) DO UPDATE SET
            payload_json = excluded.payload_json,
            updated_at   = excluded.updated_at
        """,
        (
            str(shop_id), str(start), str(end),
            json.dumps(payload or {}, ensure_ascii=False), now,
        ),
    )
    conn.commit()
    return now


def _cat_sales_row(row: Any) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return {
        "shop_id": row["shop_id"],
        "start_date": row["start_date"],
        "end_date": row["end_date"],
        "updated_at": row["updated_at"],
        "payload": payload,
    }


def get_category_sales_cache(
    shop_id: str, start: str, end: str
) -> Optional[Dict[str, Any]]:
    """读某店铺某区间的本地出单缓存；没有返回 None。"""
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM category_sales_cache "
        "WHERE shop_id=? AND start_date=? AND end_date=?",
        (str(shop_id), str(start), str(end)),
    ).fetchone()
    return _cat_sales_row(row)


def get_latest_category_sales_cache(shop_id: str) -> Optional[Dict[str, Any]]:
    """取该店铺最近一次更新的缓存（用于提示「上次更新时间 / 统计区间」）。"""
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM category_sales_cache WHERE shop_id=? "
        "ORDER BY updated_at DESC LIMIT 1",
        (str(shop_id),),
    ).fetchone()
    return _cat_sales_row(row)


# ---------------------------------------------------------------------------
# 统计信息
# ---------------------------------------------------------------------------
def db_stats() -> Dict[str, Any]:
    """数据库总览统计。"""
    conn = get_conn()
    shops_cnt = conn.execute("SELECT COUNT(*) as c FROM shops").fetchone()["c"]
    products_cnt = conn.execute("SELECT COUNT(*) as c FROM products").fetchone()["c"]
    st_cnt = conn.execute("SELECT COUNT(*) as c FROM ad_search_terms_daily").fetchone()["c"]
    st_orders = conn.execute(
        "SELECT COUNT(*) as c FROM ad_search_terms_daily WHERE ad_orders >= 1"
    ).fetchone()["c"]
    return {
        "shops": shops_cnt,
        "products": products_cnt,
        "search_terms_total": st_cnt,
        "search_terms_with_orders": st_orders,
        "db_path": DB_PATH,
    }


# 启动时自动建表
try:
    init_db()
except Exception:
    # 数据库可能尚未就绪（如 data 目录不存在），延迟到首次调用时建表
    pass
