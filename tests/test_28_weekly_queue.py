# -*- coding: utf-8 -*-
"""v2.32 验收测试：每周预筛队列 v3（只读）+ 西柚候选补全。

用内存 SQLite + 临时缓存目录 + 注入的活动报表 / 近 30 天产品报表 loader 构造合成数据，锁死：
  1. 窗口 D-16 ~ D-3 与按本地数据最新日期截断；只读（所有 SQL 必须是 SELECT）
  2. 日本站 10% 消费税口径：税抜销售额 / 税抜利润 / 税抜 TACOS；跨 SKU 归因标 cross_sku 且不进 TACOS 观察
  3. 毛利异常：毛利率 > 65% 标 margin_suspect；无缓存按 售价×25% 估算并标记
  4. 失血词：0 单且花费 ≥ min(0.8×毛利, 1500)；单次爆表 花费 ≥ min(2×毛利, 3000)；活动级暂停优先（折叠）
  5. 死活动：30 天 0 曝光必须创建满 30 天；7~30 天 / 创建日期未知 → 冷启动；<7 天跳过
  6. 预算受限赢家 / 父体级失血兜底 / 店铺级熔断 / 重复复制活动清理
  7. 待收割（近 30 天 ≥ 2 单且 ACOS ≤ 目标×1.2）/ 1 单潜力池 / 已有 Exact 去重
  8. 30 天滚动 TACOS 观察：protect / harvest_only / tacos_bad
  9. 西柚补全 enrich_with_xiyou（假 client，不真实调 MCP）：翻译 / 搜索量 / 品牌词立即否定 /
     FBM 折算 CPC / FBM 胜率参考 / 0 曝光手动关键词查搜索量 / 自动活动人工核对
"""
import datetime
import json
import os
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

# 避免导入 core 时把项目内 data/ 当成数据目录
os.environ.setdefault("SELLFOX_HOME", tempfile.mkdtemp(prefix="sf_test_wq3_"))

from core import weekly_queue as wq  # noqa: E402

OK = FAIL = 0


def check(name, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [PASS] {name} {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


class ReadOnlyConn:
    def __init__(self, conn):
        self._conn = conn
        self.statements = []

    def execute(self, sql, params=()):
        head = sql.strip().split(None, 1)[0].upper() if sql.strip() else ""
        if head not in ("SELECT", "WITH", "PRAGMA"):
            raise AssertionError(f"只读模块执行了写语句: {sql[:60]}")
        self.statements.append(head)
        return self._conn.execute(sql, params)


TODAY = datetime.date(2026, 12, 24)
WIN_START, WIN_END = "2026-12-07", "2026-12-20"
START30 = "2026-11-21"


def make_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE shops (shop_id TEXT, shop_name TEXT);
        CREATE TABLE products (shop_id TEXT, parent_sku TEXT, msku TEXT, sku TEXT,
                               asin TEXT, price REAL);
        CREATE TABLE product_board_cache (shop_id TEXT, start_date TEXT, end_date TEXT,
                                          payload TEXT, generated_at TEXT);
        CREATE TABLE ad_search_terms_daily (
            report_date TEXT, shop_id TEXT, shop_name TEXT, campaign_id TEXT,
            campaign_name TEXT, search_term TEXT, match_type TEXT, impressions INTEGER,
            clicks INTEGER, ad_cost REAL, ad_orders INTEGER, ad_sales REAL,
            asin TEXT, msku TEXT
        );
        """
    )
    conn.executemany("INSERT INTO shops VALUES (?,?)", [
        ("100001", "测试店一"), ("100002", "测试店二"),
    ])
    conn.executemany("INSERT INTO products VALUES (?,?,?,?,?,?)", [
        ("100001", "P1", "M1", "M1", "A1", 1000.0),
        ("100001", "P2", "M2", "M2", "A2", 2000.0),
        ("100001", "P4", "M4", "M4", "A4", 1200.0),
        ("100001", "P6", "M6", "M6", "A6", 800.0),
        ("100001", "P8", "M8", "M8", "A8", 20000.0),
        ("100002", "P3", "M3", "M3", "A3", 800.0),
        ("100002", "P5", "M5", "M5", "A5", 50.0),
    ])

    def board(shop, start, end, metrics, gen):
        payload = {"range": {"start": start, "end": end}, "metrics": metrics}
        conn.execute(
            "INSERT INTO product_board_cache VALUES (?,?,?,?,?)",
            (shop, start, end, json.dumps(payload, ensure_ascii=False), gen),
        )

    # 最新一份 metrics 为空 → 跳过；2 天短周期 → 被 14 天缓存替换
    board("100001", "2026-12-01", "2026-12-14", {}, "2026-12-24T12:00:00")
    board("100001", "2026-12-20", "2026-12-21",
          {"P1": {"qty": 1, "sales": 10, "profit": 99999, "ad_cost": 0, "ad_sales": 0}},
          "2026-12-23T12:00:00")
    board("100001", "2026-12-01", "2026-12-14", {
        # P1: 含税 11000 → 税抜 10000；利润 3500 → 税抜 2500；单件毛利 250；毛利率 25%
        "P1": {"qty": 10, "sales": 11000, "profit": 3500, "ad_cost": 800, "ad_sales": 5000},
        # P2: 税抜 4000 / 税抜利润 1600 / 单件 400 / 毛利率 40%
        "P2": {"qty": 4, "sales": 4400, "profit": 2000, "ad_cost": 600, "ad_sales": 2400},
        # P4: 毛利率 70% → 毛利异常高
        "P4": {"qty": 5, "sales": 5500, "profit": 4000, "ad_cost": 100, "ad_sales": 1000},
        # P6: 跨 SKU（广告销售 > 税抜总销售）
        "P6": {"qty": 1, "sales": 1100, "profit": 500, "ad_cost": 100, "ad_sales": 1500},
        # P8: 高客单，单件毛利 5000 → 失血封顶 1500
        "P8": {"qty": 2, "sales": 22000, "profit": 12000, "ad_cost": 100, "ad_sales": 500},
    }, "2026-12-20T12:00:00")
    board("100002", "2026-12-01", "2026-12-14", {
        "P3": {"qty": 10, "sales": 11000, "profit": 3000, "ad_cost": 6000, "ad_sales": 0},
    }, "2026-12-20T12:00:00")

    terms = [
        # ---- 14 天窗口（12-07 ~ 12-20）----
        ("2026-12-10", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "T_BLEED_ZERO", "close_match", 100, 20, 250, 0, 0),
        ("2026-12-10", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "T_BAD1", "broad", 200, 30, 550, 1, 550),
        ("2026-12-10", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "ベッセル バケツ", "broad", 150, 15, 300, 0, 0),
        ("2026-12-10", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "T_BELOW", "close_match", 50, 5, 199, 0, 0),
        ("2026-12-10", "100001", "测试店一", "C_DEADLOSS", "P1_手动_T_DEADLOSS_TERM_宽泛匹配",
         "T_DEADLOSS_TERM", "phrase", 300, 40, 600, 0, 0),
        ("2026-12-10", "100001", "测试店一", "C_P8_AUTO", "自动-P8-20261001",
         "T_CAP_ZERO", "broad", 400, 50, 1500, 0, 0),
        ("2026-12-10", "100001", "测试店一", "C_P8_AUTO", "自动-P8-20261001",
         "T_CAP_BELOW", "broad", 400, 50, 1499, 0, 0),
        ("2026-12-10", "100001", "测试店一", "C_EXACT", "P1_手动_T_EXISTING_精准匹配",
         "T_EXISTING", "exact", 100, 10, 30, 3, 300),
        ("2026-12-10", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "T_EXISTING", "phrase", 60, 6, 15, 2, 200),
        ("2026-12-10", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "T_HARVEST3", "close_match", 120, 12, 150, 2, 300),
        ("2026-12-10", "100002", "测试店二", "C_EST", "自动-P5-20261101",
         "T_EST", "broad", 80, 8, 12, 0, 0),
        # ---- 30 天窗口内、14 天窗口外（11-21 ~ 12-06）----
        ("2026-11-25", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "T_HARVEST1", "close_match", 200, 20, 20, 2, 200),
        ("2026-11-25", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "T_ONE", "broad", 100, 10, 10, 1, 100),
        # ---- 窗口外（12-05 之前 14 天窗口外、30 天窗口内）不计入 14 天失血 ----
        ("2026-12-05", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "T_OLD", "close_match", 500, 100, 5000, 0, 0),
        # ---- 数据截止日（12-20）----
        ("2026-12-20", "100001", "测试店一", "C_EXACT", "P1_手动_T_EXISTING_精准匹配",
         "T_LATEST", "exact", 5, 0, 0, 0, 0),
    ]
    for t in terms:
        conn.execute(
            "INSERT INTO ad_search_terms_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (t[0], t[1], t[2], t[3], t[4], t[5], t[6], t[7], t[8], t[9], t[10], t[11],
             "A1", "M1"),
        )
    conn.commit()
    return conn


def camp(shop, cid, parent, name, state="enabled", budget=50.0, shared=False,
         imp=100, clicks=10, cost=0.0, orders=0, sales=0.0, created="2026-09-01",
         targeting="auto", ttype="auto"):
    return {
        "campaign_id": cid, "shop_id": shop, "parent_sku": parent, "name": name,
        "state": state, "targeting_type": targeting, "type": "sp",
        "daily_budget": budget, "impressions": imp, "clicks": clicks, "ad_cost": cost,
        "ad_orders": orders, "ad_sales": sales, "created_at": created, "start_date": created,
        "shared": shared, "parent_count": 3 if shared else 1,
        "period_start": "", "period_end": "", "source": "campaign_report",
    }


REPORT_ROWS = [
    # ---- 店一 ----
    camp("100001", "C_WIN", "P1", "P1_手动_T_WIN_A_精准匹配", budget=70.0, imp=1000,
         clicks=50, cost=800, orders=5, sales=5000, created="2026-11-01",
         targeting="manual", ttype="manual"),
    camp("100001", "C_WIN_P2", "P2", "P2_手动_T_WIN_B_精准匹配", budget=50.0, imp=800,
         clicks=40, cost=600, orders=1, sales=2400, created="2026-11-01",
         targeting="manual", ttype="manual"),
    camp("100001", "C_AUTO", "P1", "自动-P1-20261101", budget=30.0, imp=3000,
         clicks=40, cost=300, orders=2, sales=600, created="2026-11-01"),
    camp("100001", "C_DEADLOSS", "P1", "P1_手动_T_DEADLOSS_TERM_宽泛匹配", budget=40.0,
         imp=500, clicks=40, cost=600, orders=0, sales=0, created="2026-09-01",
         targeting="manual", ttype="manual"),
    camp("100001", "C_ZERO", "P1", "自动-P1-20261001", budget=20.0, imp=0, clicks=0,
         cost=0, orders=0, sales=0, created="2026-10-01"),
    camp("100001", "C_MANUAL_ZERO", "P1", "P1_手动_電気バケツ_精准匹配", budget=20.0,
         imp=0, clicks=0, cost=0, orders=0, sales=0, created="2026-10-01",
         targeting="manual", ttype="manual"),
    camp("100001", "C_MANUAL_ZERO2", "P1", "P1_手动_無データ語_精准匹配", budget=20.0,
         imp=0, clicks=0, cost=0, orders=0, sales=0, created="2026-10-01",
         targeting="manual", ttype="manual"),
    camp("100001", "C_RECENT", "P1", "自动-P1-20261215", budget=20.0, imp=0, clicks=0,
         cost=0, orders=0, sales=0, created="2026-12-15"),
    camp("100001", "C_MID", "P1", "自动-P1-20261201", budget=20.0, imp=0, clicks=0,
         cost=0, orders=0, sales=0, created="2026-12-01"),
    camp("100001", "C_TODAY", "P1", "自动-P1-20261222", budget=20.0, imp=0, clicks=0,
         cost=0, orders=0, sales=0, created="2026-12-22"),
    camp("100001", "C_UNKNOWN", "P1", "自动-老活动", budget=20.0, imp=0, clicks=0,
         cost=0, orders=0, sales=0, created=""),
    camp("100001", "C_SHARED", "P1", "组合-20260101", budget=20.0, imp=0, clicks=0,
         cost=0, orders=0, sales=0, created="2026-10-01", shared=True),
    camp("100001", "C_PAUSED", "P1", "自动-P1-暂停", state="paused", budget=20.0, imp=0,
         clicks=0, cost=0, orders=0, sales=0, created="2026-10-01"),
    camp("100001", "DUP_A", "P1", "P1_自动_投流-复制4", budget=60.0, imp=600, clicks=20,
         cost=200, orders=3, sales=900, created="2026-11-10"),
    camp("100001", "DUP_B", "P1", "P1_自动_投流 复制 5", budget=60.0, imp=500, clicks=18,
         cost=250, orders=1, sales=300, created="2026-11-12"),
    camp("100001", "DUP_C", "P1", "P1_自动_投流", budget=60.0, imp=300, clicks=8,
         cost=100, orders=0, sales=0, created="2026-10-20"),
    camp("100001", "C_P8_AUTO", "P8", "自动-P8-20261001", budget=120.0, imp=800,
         clicks=80, cost=2999, orders=0, sales=0, created="2026-10-01"),
    # 全组 0 单 0 销售：新复制品 0 花费 0 曝光，老活动有曝光 → 应保留有曝光的老活动
    camp("100001", "DUP_Z_OLD", "P8", "自动-P8-投流-复制1", budget=40.0, imp=120, clicks=3,
         cost=6, orders=0, sales=0, created="2026-11-20"),
    camp("100001", "DUP_Z_NEW", "P8", "自动-P8-投流 复制 2", budget=40.0, imp=0, clicks=0,
         cost=0, orders=0, sales=0, created="2026-12-20"),
    # ---- 店二 ----
    camp("100002", "C_S2_BIG", "P3", "自动-P3-20261001", budget=50.0, imp=500, clicks=50,
         cost=6000, orders=0, sales=0, created="2026-10-01"),
    camp("100002", "C_EST", "P5", "自动-P5-20261101", budget=20.0, imp=50, clicks=2,
         cost=12, orders=0, sales=0, created="2026-11-01"),
    camp("100002", "C_S2_AUTO", "P3", "自动-P3-备用", budget=20.0, imp=500, clicks=5,
         cost=5, orders=0, sales=0, created="2026-11-01"),
    camp("100002", "C_NOEXPO", "P3", "自动-P3-20261001b", budget=20.0, imp=0, clicks=0,
         cost=0, orders=0, sales=0, created="2026-10-01"),
]


def report_loader(shop_id, start, end):
    return [dict(r) for r in REPORT_ROWS if r["shop_id"] == shop_id]


def metrics_loader(shop_id, start, end):
    """近 30 天产品报表（父 SKU 维度原始指标，含税口径，与 product_sales.build_metrics 同构）。"""
    def raw(qty, orders, sales, profit, ad_cost, ad_sales):
        return {"qty": qty, "orders": orders, "sales": sales, "profit": profit,
                "ad_cost": ad_cost, "ad_clicks": 10, "ad_sales": ad_sales,
                "purchase_cost": 0.0, "sessions": 0, "cancelled": 0, "refunds": 0,
                "parent_asin": "A", "rows": 1}

    if shop_id == "100001":
        return {
            "P1": raw(10, 5, 11000, 3500, 1000, 3000),
            "P2": raw(4, 1, 4400, 2000, 1500, 2000),
            "P4": raw(5, 2, 5500, 4000, 100, 1000),
            "P6": raw(1, 1, 1100, 500, 100, 1500),
            "P8": raw(2, 0, 22000, 12000, 100, 500),
        }
    if shop_id == "100002":
        return {"P3": raw(10, 0, 11000, 3000, 6000, 0)}
    return {}


class FakeXiyou:
    def __init__(self):
        self.usage_before = None

    def quota_remote(self):
        return {"ok": True, "data": {
            "planName": "free", "accountStatus": "ACTIVE",
            "weekly": {"used": 10, "limit": 10000, "remaining": 9990, "resetTime": "2026-12-28 00:00:00"},
            "monthly": {"used": 10, "limit": 30000, "remaining": 29990, "resetTime": "2026-12-31 00:00:00"},
        }}

    def translate(self, keywords, batch=100):
        return {k: f"译:{k}" for k in keywords}

    def keyword_info(self, keywords, country="JP", batch=100):
        data = {
            "t_bleed_zero": {"abaReport": {"weeklySearchVolume": 120, "searchFrequencyRank": 5000},
                             "costPerClick": {"value": 40, "minSuggestedBid": 30, "maxSuggestedBid": 50},
                             "searchTermZh": "流血流词"},
            "t_deadloss_term": {"abaReport": {"weeklySearchVolume": 300}, "costPerClick": {"value": 30}},
            "t_cap_zero": {"abaReport": {"weeklySearchVolume": 90}, "costPerClick": {"value": 20}},
            "t_est": {"abaReport": {"weeklySearchVolume": 60}, "costPerClick": {"value": 15}},
            "t_harvest1": {"abaReport": {"weeklySearchVolume": 800}, "costPerClick": {"value": 50}},
            "t_one": {"abaReport": {"weeklySearchVolume": 500}, "costPerClick": {"value": 50},
                      "searchTermZh": "潜力词"},
            "電気バケツ": {"abaReport": {"weeklySearchVolume": 800}, "costPerClick": {"value": 60}},
            "ベッセル バケツ": {"abaReport": {"weeklySearchVolume": 40}, "costPerClick": {"value": 25}},
        }
        return {k.lower(): data[k.lower()] for k in keywords if k.lower() in data}

    def keyword_asin_analysis(self, keyword, country="JP", page_size=5):
        if keyword == "T_ONE":
            return {"ok": True, "items": [
                {"asin": "B0TEST0001", "asinInfo": {"title": "t1", "price": 1200, "stars": 3.8, "ratings": 12}},
                {"asin": "B0TEST0002", "asinInfo": {"title": "t2", "price": 1500, "stars": 4.5, "ratings": 100}},
            ], "total": 2}
        return {"ok": True, "items": [], "total": 0}

    def asin_info(self, asins, country="JP"):
        all_data = {
            "B0TEST0001": {"fulfillmentType": "FBM", "stars": 3.8, "ratings": 12, "price": 1200, "title": "t1", "brand": "B1"},
            "B0TEST0002": {"fulfillmentType": "AMZ", "stars": 4.5, "ratings": 100, "price": 1500, "title": "t2", "brand": "B2"},
        }
        return {a: all_data[a] for a in asins if a in all_data}

    def stats(self):
        return {
            "calls": 3, "cache_hits": 1, "credits_spent": 7.0, "credits_cached": 2.0,
            "skipped": [], "errors": [], "usage": {"week_used": 17.0, "month_used": 17.0,
                                                  "week_limit": 10000, "month_limit": 30000,
                                                  "week_remaining": 9983, "month_remaining": 29983},
        }


CONN = make_db()
RO = ReadOnlyConn(CONN)
CACHE = tempfile.mkdtemp(prefix="sf_wq3_cache_")
RESULT = wq.build_queue(today=TODAY, limit=50, conn=RO, cache_dir=CACHE,
                        report_loader=report_loader, metrics_loader=metrics_loader)

print("=" * 78)
print("v2.32 验收：每周预筛队列 v3（只读 + 税抜 + 活动报表口径 + 西柚补全）")
print("=" * 78)

print("\n[1] 窗口、只读与数据源")
win = RESULT["window"]
check("窗口起点 = 数据截止日 - 13 天", win["start"] == WIN_START, win["start"])
check("窗口终点 = min(today-3, 数据最新日期)", win["end"] == WIN_END, win["end"])
check("窗口按数据截止日截断并在说明里提示", "已按数据截止日截断" in win["note"], win["note"])
check("只读标记为 True", RESULT["readonly"] is True)
check("全部 SQL 都是 SELECT", set(RO.statements) <= {"SELECT"}, str(set(RO.statements)))
check("30 天滚动窗口 = 11-21 ~ 12-20",
      RESULT["window_30d"]["start"] == START30 and RESULT["window_30d"]["end"] == WIN_END,
      json.dumps(RESULT["window_30d"], ensure_ascii=False))
check("活动报表来自 campaign_report（非明细缓存）",
      RESULT["sources"]["campaign_report"]["100001"]["source"] == "campaign_report"
      and RESULT["sources"]["campaign_report"]["100001"]["ok"] is True)
check("近 30 天产品报表已加载", RESULT["sources"]["rolling_metrics"]["100001"]["ok"] is True
      and RESULT["sources"]["rolling_metrics"]["100001"]["count"] == 5)
check("口径说明 warning 存在",
      any("搜索词表只用于词级明细行" in w for w in RESULT["warnings"]), str(RESULT["warnings"]))

print("\n[2] 消费税口径与毛利审计")
bl = RESULT["bleeding_terms"]
bmap = {r["search_term"]: r for r in bl["rows"]}
z = bmap.get("T_BLEED_ZERO", {})
check("单件毛利按税抜：P1 (3500-1000)/10 = 250", z.get("unit_profit") == 250.0,
      str(z.get("unit_profit")))
check("目标 ACOS = 税抜毛利率 25% × 0.65 = 0.1625", abs((z.get("target_acos") or 0) - 0.1625) < 1e-6,
      str(z.get("target_acos")))
check("毛利率 70% 的 P4 标 margin_suspect", z.get("margin_suspect") is False and
      any(x["parent_sku"] == "P4" and x["profit_rate"] == 0.7 for x in RESULT["audit"]["high_margin_parents"]),
      json.dumps(RESULT["audit"]["high_margin_parents"], ensure_ascii=False)[:160])
check("audit 高毛利父体共 1 个（P4）", RESULT["audit"]["high_margin_total"] == 1,
      str(RESULT["audit"]["high_margin_total"]))
check("毛利异常 warning 提示", any("毛利异常高" in w for w in RESULT["warnings"]))
sm = {x["shop_id"]: x for x in RESULT["store_metrics"]}
check("店铺 100001 税抜销售额 = 40000、TACOS = 2800/40000 = 7%",
      sm["100001"]["sales_ex_30d"] == 40000.0 and abs(sm["100001"]["tacos_30d"] - 0.07) < 1e-4,
      json.dumps(sm["100001"], ensure_ascii=False)[:200])

print("\n[3] 失血搜索词（封顶 + 折叠）")
check("失血词共 5 条（店一 4 + 店二 1）", bl["total"] == 5, str(bl["total"]))
check("窗口外的 T_OLD 不计入 14 天失血", "T_OLD" not in bmap)
check("0 单且花费 250 ≥ min(0.8×250=200, 1500) → zero_order",
      z.get("kind") == "zero_order" and z.get("threshold") == 200.0, json.dumps(z, ensure_ascii=False)[:160])
check("1 单 ACOS 爆表且花费 550 ≥ min(2×250=500, 3000) → bad_single_order",
      bmap.get("T_BAD1", {}).get("kind") == "bad_single_order" and bmap["T_BAD1"]["threshold"] == 500.0)
check("高客单 P8 失血封顶：花费 1500 = min(0.8×5000, 1500) → 列入",
      bmap.get("T_CAP_ZERO", {}).get("threshold") == 1500.0 and bmap["T_CAP_ZERO"]["kind"] == "zero_order")
check("高客单封顶边界：花费 1499 < 1500 → 不列入", "T_CAP_BELOW" not in bmap)
check("花费 199 < 阈值 200 → 不列入", "T_BELOW" not in bmap)
fb = RESULT["folded_bleeding"]
fmap = {r["search_term"]: r for r in fb["rows"]}
check("所属活动已进死活动清单的词折叠到 folded_bleeding",
      "T_DEADLOSS_TERM" in fmap and "T_DEADLOSS_TERM" not in bmap and fb["total"] == 1,
      str(fb["total"]))
check("折叠词动作以活动级暂停为先", fmap.get("T_DEADLOSS_TERM", {}).get("action", "").startswith("先暂停所属活动"))
check("折叠词带 folded_reason", "活动级暂停优先" in fmap.get("T_DEADLOSS_TERM", {}).get("folded_reason", ""))
est = bmap.get("T_EST", {})
check("无毛利缓存父体 P5 按 售价 50×25% = 12.5 估算并标记",
      est.get("unit_profit_estimated") is True and est.get("unit_profit") == 12.5,
      json.dumps(est, ensure_ascii=False)[:160])
check("P5 估算阈值 min(0.8×12.5=10, 1500) = 10，花费 12 → 列入", est.get("threshold") == 10.0)

print("\n[4] 死活动 / 冷启动")
dead = RESULT["dead_campaigns"]
dmap = {r["campaign_id"]: r for r in dead["rows"]}
check("死活动共 6 条（0 曝光 4 条）", dead["total"] == 6 and dead["no_exposure_total"] == 4,
      f"{dead['total']} / {dead['no_exposure_total']}")
cz = dmap.get("C_ZERO", {})
check("创建满 30 天且近 30 天 0 曝光 → no_exposure",
      cz.get("kind") == "no_exposure" and cz.get("age_days") == 84 and cz.get("created_at") == "2026-10-01",
      json.dumps(cz, ensure_ascii=False)[:200])
check("手动关键词活动抽出关键词（電気バケツ）", cz.get("campaign_keyword") == "")
check("C_MANUAL_ZERO 抽出关键词 電気バケツ",
      dmap.get("C_MANUAL_ZERO", {}).get("campaign_keyword") == "電気バケツ",
      str(dmap.get("C_MANUAL_ZERO", {}).get("campaign_keyword")))
cdl = dmap.get("C_DEADLOSS", {})
check("14 天 0 单且花费 600 ≥ min(2×250=500, 3000) → loss_making",
      cdl.get("kind") == "loss_making" and cdl.get("spend") == 600.0 and cdl.get("threshold") == 500.0)
check("P1 近 30 天 TACOS 达标 → tacos_protect True（先优化不直接关）",
      cdl.get("tacos_protect") is True and cdl.get("action_level") == "optimize")
cs = RESULT["cold_start"]
cmap = {r["campaign_id"]: r for r in cs["rows"]}
check("冷启动共 3 条（C_RECENT 9 天 / C_MID 23 天 / C_UNKNOWN 未知）",
      cs["total"] == 3 and set(cmap) == {"C_RECENT", "C_MID", "C_UNKNOWN"}, str(sorted(cmap)))
check("未满 30 天的 0 曝光活动不判死", "C_RECENT" not in dmap and "C_MID" not in dmap)
check("创建 2 天的 C_TODAY 不列入任何清单", "C_TODAY" not in dmap and "C_TODAY" not in cmap)
check("共享活动 / 暂停活动不判死",
      "C_SHARED" not in dmap and "C_PAUSED" not in dmap)
check("loss_making 排在 no_exposure 前", dead["rows"][0]["kind"] == "loss_making")

print("\n[5] 预算受限赢家 / 父体兜底 / 店铺熔断 / 重复活动")
winners = RESULT["budget_winners"]
wmap = {r["campaign_id"]: r for r in winners["rows"]}
check("赢家共 2 个", winners["total"] == 2, str(winners["total"]))
check("C_WIN：ACOS 0.16 ≤ 目标 0.1625 且预算利用率 ≥ 80%",
      "C_WIN" in wmap and abs(wmap["C_WIN"]["acos"] - 0.16) < 1e-6
      and wmap["C_WIN"]["utilization"] >= 0.8, json.dumps(wmap.get("C_WIN"), ensure_ascii=False)[:200])
check("C_WIN 父体近 30 天 TACOS 10% ≤ 16.25% → tacos_ok True", wmap.get("C_WIN", {}).get("tacos_ok") is True)
check("C_WIN_P2：ACOS 25% ≤ 26% 但 TACOS 37.5% 超标 → tacos_ok False",
      "C_WIN_P2" in wmap and wmap["C_WIN_P2"]["tacos_ok"] is False)
check("预算没打满的 C_AUTO 不列入", "C_AUTO" not in wmap)
check("亏损活动 C_DEADLOSS 不列入", "C_DEADLOSS" not in wmap)
pb = RESULT["parent_bleeding"]
pmap = {r["parent_sku"]: r for r in pb["rows"]}
check("父体级失血兜底：P8（3005 ≥ min(0.3×5000=1500, 2500)）列入",
      "P8" in pmap and pmap["P8"]["threshold"] == 1500.0 and pmap["P8"]["spend"] == 3005.0,
      json.dumps(pmap.get("P8"), ensure_ascii=False)[:200])
check("父体级失血兜底：P3（6000 ≥ min(0.3×200=60, 2500)）列入", "P3" in pmap)
check("父体有出单的 P1 不进父体兜底", "P1" not in pmap)
sa = RESULT["store_alerts"]
smap = {r["shop_id"]: r for r in sa["rows"]}
check("店铺 100002：0 单且花费 6017 ≥ 5000 → 熔断告警", "100002" in smap and len(smap["100002"]["reasons"]) == 1,
      json.dumps(smap.get("100002", {}).get("reasons"), ensure_ascii=False))
check("熔断告警列出花费 Top 父体（含 P3）",
      smap["100002"]["top_parents"][0]["parent_sku"] == "P3"
      and smap["100002"]["top_parents"][0]["spend"] == 6005.0)
check("店铺 100001 未触发熔断", "100001" not in smap)
dup = RESULT["duplicate_campaigns"]
check("重复复制活动识别 2 组 5 条", dup["groups"] == 2 and dup["total"] == 5,
      f"{dup['groups']} / {dup['total']}")
drows = {r["campaign_id"]: r for r in dup["rows"]}
check("保留出单最优的 DUP_A，其余标建议暂停",
      drows.get("DUP_A", {}).get("keep") is True and drows.get("DUP_B", {}).get("keep") is False
      and drows.get("DUP_C", {}).get("keep") is False)
check("全组 0 单时不保留 0 花费 0 曝光的新复制品，改保留有曝光的 DUP_Z_OLD",
      drows.get("DUP_Z_OLD", {}).get("keep") is True and drows.get("DUP_Z_NEW", {}).get("keep") is False
      and "曝光最高" in (drows.get("DUP_Z_OLD", {}).get("action") or ""),
      str(drows.get("DUP_Z_OLD", {}).get("action")))
check("归一化剥离 复制4 / 复制 5 / 无后缀",
      wq._norm_dup_name("P1_自动_投流-复制4") == wq._norm_dup_name("P1_自动_投流 复制 5")
      == wq._norm_dup_name("P1_自动_投流") == "p1_自动_投流")

print("\n[6] 待收割（30 天 ≥ 2 单）/ 1 单潜力池")
hv = RESULT["harvest_terms"]
hmap = {r["search_term"]: r for r in hv["rows"]}
check("待收割共 1 条（T_HARVEST1，30 天窗口内出 2 单）",
      hv["total"] == 1 and "T_HARVEST1" in hmap, str(hv["total"]))
check("待收割按近 30 天窗口取数（11-25 的 T_HARVEST1 计入）",
      hmap.get("T_HARVEST1", {}).get("ad_orders") == 2 and hmap["T_HARVEST1"]["window_days"] == 30)
check("已有同词 Exact 的 T_EXISTING 不列入", "T_EXISTING" not in hmap)
check("出 2 单但 ACOS 50% 爆表的 T_HARVEST3 不列入", "T_HARVEST3" not in hmap)
pool = RESULT["one_order_pool"]
pmap2 = {r["search_term"]: r for r in pool["rows"]}
check("仅 1 单的 T_ONE 归入 1 单潜力池，不直接进待收割",
      pool["total"] == 1 and "T_ONE" in pmap2 and "T_ONE" not in hmap, str(pool["total"]))

print("\n[7] 近 30 天滚动 TACOS 观察")
tacos = RESULT["tacos_watch"]
tmap = {r["parent_sku"]: r for r in tacos["rows"]}
check("观察共 3 条（P1 protect / P2 tacos_bad / P4 harvest_only）",
      tacos["total"] == 3 and set(tmap) == {"P1", "P2", "P4"}, str(sorted(tmap)))
check("P1：ACOS 33.3% 超标但 TACOS 10% 达标、自然占比 70% → protect",
      tmap.get("P1", {}).get("kind") == "protect" and abs(tmap["P1"]["natural_share"] - 0.7) < 1e-3,
      json.dumps(tmap.get("P1"), ensure_ascii=False)[:200])
check("P2：TACOS 37.5% > 26%×1.3 且 ACOS 75% > 26% → tacos_bad",
      tmap.get("P2", {}).get("kind") == "tacos_bad")
check("P4：ACOS 10% ≤ 目标×0.6 且自然占比 80% → harvest_only",
      tmap.get("P4", {}).get("kind") == "harvest_only")
check("跨 SKU 归因的 P6 不进 TACOS 观察（自然占比置空）",
      "P6" not in tmap and RESULT["tacos_watch"]["rows"][0]["tacos_source"] == "rolling30")
check("观察按广告花费从高到低排序",
      [r["parent_sku"] for r in tacos["rows"]] == ["P2", "P1", "P4"],
      str([r["parent_sku"] for r in tacos["rows"]]))

print("\n[8] 参数与边界")
r_s2 = wq.build_queue(shop_id="100002", today=TODAY, limit=50, conn=CONN, cache_dir=CACHE,
                      report_loader=report_loader, metrics_loader=metrics_loader)
check("按店铺筛选：只保留店二失血词 T_EST",
      r_s2["bleeding_terms"]["total"] == 1 and r_s2["bleeding_terms"]["rows"][0]["search_term"] == "T_EST",
      str(r_s2["bleeding_terms"]["total"]))
check("按店铺筛选：店二死活动 2 条（C_S2_BIG / C_NOEXPO）、收割 0",
      r_s2["dead_campaigns"]["total"] == 2 and r_s2["harvest_terms"]["total"] == 0,
      json.dumps(r_s2["summary"], ensure_ascii=False))
r_lim = wq.build_queue(today=TODAY, limit=1, conn=CONN, cache_dir=CACHE,
                       report_loader=report_loader, metrics_loader=metrics_loader)
check("limit 截断展示条数但 total 保持完整",
      r_lim["bleeding_terms"]["total"] == 5 and len(r_lim["bleeding_terms"]["rows"]) == 1
      and r_lim["dead_campaigns"]["total"] == 6 and len(r_lim["dead_campaigns"]["rows"]) == 1)
r_over = wq.build_queue(today=TODAY, limit=50, target_acos=0.5, conn=CONN, cache_dir=CACHE,
                        report_loader=report_loader, metrics_loader=metrics_loader)
over_map = {r["parent_sku"]: r for r in r_over["tacos_watch"]["rows"]}
check("目标 ACOS 覆盖生效（P1 不再 protect，P2 转 protect，P4/P8 转 harvest_only）",
      r_over["tacos_watch"]["total"] == 3 and over_map.get("P1") is None
      and over_map.get("P2", {}).get("kind") == "protect"
      and over_map.get("P4", {}).get("kind") == "harvest_only"
      and over_map.get("P8", {}).get("kind") == "harvest_only",
      json.dumps(r_over["summary"], ensure_ascii=False))
check("阈值块回传覆盖后的 target_acos", r_over["thresholds"]["target_acos_override"] == 0.5)
check("阈值块包含新封顶与三层兜底",
      r_over["thresholds"]["spend_cap_yen"] == 1500.0
      and r_over["thresholds"]["dead_spend_cap_yen"] == 3000.0
      and r_over["thresholds"]["parent_bleed_cap_yen"] == 2500.0
      and r_over["thresholds"]["store_zero_order_cap_yen"] == 5000.0)
r_empty = wq.build_queue(today=TODAY, limit=20, conn=CONN, cache_dir=tempfile.mkdtemp(),
                         report_loader=lambda s, a, b: [], metrics_loader=lambda s, a, b: {})
check("没有活动报表时给出 warning 且死活动为空",
      any("未找到活动报表" in w for w in r_empty["warnings"]) and r_empty["dead_campaigns"]["total"] == 0,
      str(r_empty["warnings"]))
check("summary 汇总与各块 total 一致",
      RESULT["summary"]["bleeding_terms"] == bl["total"]
      and RESULT["summary"]["folded_bleeding"] == fb["total"]
      and RESULT["summary"]["dead_campaigns"] == dead["total"]
      and RESULT["summary"]["dead_no_exposure"] == dead["no_exposure_total"]
      and RESULT["summary"]["cold_start"] == cs["total"]
      and RESULT["summary"]["budget_winners"] == winners["total"]
      and RESULT["summary"]["parent_bleeding"] == pb["total"]
      and RESULT["summary"]["duplicate_groups"] == dup["groups"]
      and RESULT["summary"]["store_alerts"] == sa["total"]
      and RESULT["summary"]["harvest_terms"] == hv["total"]
      and RESULT["summary"]["one_order_pool"] == pool["total"]
      and RESULT["summary"]["tacos_watch"] == tacos["total"])

print("\n[9] 西柚候选补全（假 client）")
fake = FakeXiyou()
R2 = wq.build_queue(today=TODAY, limit=50, conn=CONN, cache_dir=CACHE,
                    report_loader=report_loader, metrics_loader=metrics_loader)
R2 = wq.enrich_with_xiyou(R2, conn=CONN, client=fake, run_budget=100.0)
xy = R2.get("xiyou") or {}
check("xiyou 汇总已写入（enabled / credits_spent / usage）",
      xy.get("enabled") is True and xy.get("credits_spent") == 7.0 and xy.get("calls") == 3,
      json.dumps(xy, ensure_ascii=False)[:200])
check("补全关键词数量 = 失血/折叠/潜力池/0 曝光手动词",
      xy.get("keywords_bleeding") == 6 and xy.get("keywords_pool") == 1 and xy.get("keywords_dead") == 7,
      f"{xy.get('keywords_bleeding')}/{xy.get('keywords_pool')}/{xy.get('keywords_dead')}")
b2 = {r["search_term"]: r for r in R2["bleeding_terms"]["rows"]}
zb = b2.get("T_BLEED_ZERO", {})
check("失血词补全中文与周搜索量（中文取词指标自带字段，不再单独调西柚翻译）",
      zb.get("search_term_zh") == "流血流词" and zb.get("weekly_search_volume") == 120
      and zb.get("xiyou_matched") is True, json.dumps(zb, ensure_ascii=False)[:200])
check("有搜索量的失血词仍是先降 bid 20%", zb.get("action_level") == "reduce_bid" and "先降 bid 20%" in zb.get("action", ""))
bb = b2.get("ベッセル バケツ", {})
check("竞品品牌词（ベッセル=VESSEL）标红立即精准否定",
      bb.get("brand_term") == "VESSEL" and bb.get("action_level") == "negate_now"
      and "立即精准否定" in bb.get("action", "") and "竞品品牌词" in bb.get("action", ""),
      json.dumps(bb, ensure_ascii=False)[:200])
f2 = {r["search_term"]: r for r in R2["folded_bleeding"]["rows"]}
check("折叠词补全动作保留「先暂停所属活动」前缀",
      f2.get("T_DEADLOSS_TERM", {}).get("action", "").startswith("先暂停所属活动（词随活动中止）；若保留活动则："))
p2 = {r["search_term"]: r for r in R2["one_order_pool"]["rows"]}
po = p2.get("T_ONE", {})
check("1 单潜力池：FBM 折算 CPC = 建议竞价 50 × 0.5~0.6",
      po.get("fbm_cpc_text") == "¥25.0~¥30.0" and po.get("fbm_cpc_low") == 25.0 and po.get("fbm_cpc_high") == 30.0,
      str(po.get("fbm_cpc_text")))
check("1 单潜力池：FBM 胜率参考 = 0.6×非Prime(0.5) + 0.4×低评分(0.5) = 0.5",
      po.get("fbm_win_rate_ref") == 0.5 and po.get("non_prime_share") == 0.5
      and po.get("low_rating_share") == 0.5, json.dumps({k: po.get(k) for k in ("fbm_win_rate_ref", "non_prime_share", "low_rating_share")}))
check("1 单潜力池：补全前排 ASIN 与判定",
      len(po.get("top_asins") or []) == 2 and po.get("action_level") == "build_exact",
      str(po.get("action_level")))
d2 = {r["campaign_id"]: r for r in R2["dead_campaigns"]["rows"]}
check("0 曝光手动词有搜索量（電気バケツ 800/周）→ 建议 bid +15% 观察",
      d2.get("C_MANUAL_ZERO", {}).get("action_level") == "raise_bid"
      and "bid +15%" in d2["C_MANUAL_ZERO"]["action"] and d2["C_MANUAL_ZERO"]["weekly_search_volume"] == 800,
      json.dumps({k: d2.get("C_MANUAL_ZERO", {}).get(k) for k in ("action_level", "action", "weekly_search_volume")}, ensure_ascii=False))
check("0 曝光手动词无搜索量数据（無データ語）→ 建议暂停 / 归档",
      d2.get("C_MANUAL_ZERO2", {}).get("action_level") == "pause"
      and "暂停" in d2["C_MANUAL_ZERO2"]["action"], d2.get("C_MANUAL_ZERO2", {}).get("action"))
check("自动活动 0 曝光 → 人工核对投放/竞价",
      d2.get("C_ZERO", {}).get("action_level") == "manual_check")
c2 = {r["campaign_id"]: r for r in R2["cold_start"]["rows"]}
check("冷启动无数据词 → 观察（不直接判死）", c2.get("C_UNKNOWN", {}).get("action_level") in ("observe", "manual_check"))
all_actions = json.dumps(R2, ensure_ascii=False)
check("红线：不出现改 Listing / 主图 / 开发缺失变体建议",
      all(k not in all_actions for k in ("改 Listing", "改Listing", "换主图", "修改主图", "开发缺失变体", "补变体")))

print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(1 if FAIL else 0)
