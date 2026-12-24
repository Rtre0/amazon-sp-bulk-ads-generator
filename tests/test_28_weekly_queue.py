# -*- coding: utf-8 -*-
"""v2.31 验收测试：每周预筛队列（只读，不改广告）。

用内存 SQLite + 临时缓存目录构造一套合成数据，把 SOP v2 的 5 类判定锁死：
  1. 窗口 D-16 ~ D-3 与按本地数据最新日期截断
  2. 单件毛利取产品总览缓存，缺缓存按 售价×毛利率 估算并标记
  3. 失血搜索词：0 单且花费 ≥ 0.8 倍毛利；1 单爆表（ACOS > 目标×1.2 且花费 ≥ 2 倍毛利）
  4. 预算受限赢家：已开启 + 非共享 + ACOS ≤ 目标 + 预算消耗 ≥ 80%，附 TACOS 判定
  5. 死活动：30 天 0 曝光（近期新建 / 共享 / 暂停跳过；无日期短周期跳过）；0 单且花费 ≥ 2 倍毛利（TACOS 达标保护）
  6. 待收割新词：非 Exact 出单达标且尚无 Exact；已有 Exact / 1 单爆表不列
  7. TACOS 观察：protect / harvest_only / tacos_bad
  8. 窗口外数据不计入；店铺筛选、limit 截断、目标 ACOS 覆盖、缓存缺失 warnings
  9. 只读：所有 SQL 必须是 SELECT，不允许写库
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
os.environ.setdefault("SELLFOX_HOME", tempfile.mkdtemp(prefix="sf_test_wq_"))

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


# ---------------------------------------------------------------------------
# 只读连接包装：出现任何非 SELECT 语句直接报错
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# 合成数据
# ---------------------------------------------------------------------------
TODAY = datetime.date(2026, 12, 24)
WIN_START, WIN_END = "2026-12-07", "2026-12-20"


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
        CREATE TABLE ad_search_asin_daily (
            report_date TEXT, campaign_id TEXT, impressions INTEGER, clicks INTEGER,
            ad_cost REAL, ad_orders INTEGER, ad_sales REAL
        );
        """
    )
    conn.executemany("INSERT INTO shops VALUES (?,?)", [
        ("100001", "测试店一"), ("100002", "测试店二"),
    ])
    conn.executemany("INSERT INTO products VALUES (?,?,?,?,?,?)", [
        ("100001", "P1", "M1", "M1", "A1", 100.0),
        ("100001", "P2", "M2", "M2", "A2", 200.0),
        ("100001", "P4", "M4", "M4", "A4", 120.0),
        ("100002", "P3", "M3", "M3", "A3", 80.0),
        ("100002", "P5", "M5", "M5", "A5", 50.0),
    ])

    def board(shop, start, end, metrics, gen):
        payload = {"range": {"start": start, "end": end}, "metrics": metrics}
        conn.execute(
            "INSERT INTO product_board_cache VALUES (?,?,?,?,?)",
            (shop, start, end, json.dumps(payload, ensure_ascii=False), gen),
        )

    # S1 最新一份缓存 metrics 为空（no_data）→ 必须跳过
    board("100001", "2026-12-01", "2026-12-14", {}, "2026-12-24T12:00:00")
    # 次新一份周期只有 2 天 → 必须被更早的 14 天缓存替换
    board("100001", "2026-12-20", "2026-12-21",
          {"P1": {"qty": 1, "sales": 10, "profit": 99999, "ad_cost": 0, "ad_sales": 0}},
          "2026-12-23T12:00:00")
    # 真正的 14 天缓存
    board("100001", "2026-12-01", "2026-12-14", {
        "P1": {"qty": 10, "sales": 1000, "profit": 300, "ad_cost": 150, "ad_sales": 500},
        "P2": {"qty": 4, "sales": 800, "profit": 200, "ad_cost": 200, "ad_sales": 400},
        "P4": {"qty": 5, "sales": 500, "profit": 100, "ad_cost": 5, "ad_sales": 100},
    }, "2026-12-20T12:00:00")
    board("100002", "2026-12-01", "2026-12-14", {
        "P3": {"qty": 10, "sales": 1000, "profit": 250, "ad_cost": 200, "ad_sales": 500},
    }, "2026-12-20T12:00:00")

    terms = [
        # (date, shop, shop_name, cid, cname, term, match, imp, clicks, cost, orders, sales)
        ("2026-12-10", "100001", "测试店一", "C_WIN", "手动-精准-P1-20261101",
         "T_WIN_A", "exact", 1000, 50, 120, 5, 1500),
        ("2026-12-10", "100001", "测试店一", "C_WIN", "手动-精准-P1-20261101",
         "T_EXISTING", "exact", 10, 0, 0, 0, 0),
        ("2026-12-10", "100001", "测试店一", "C_WIN_P2", "手动-精准-P2-20261101",
         "T_WIN_C", "exact", 900, 50, 120, 5, 1500),
        ("2026-12-10", "100002", "测试店二", "C_S2_WIN", "手动-精准-P3-20261101",
         "T_S2_WIN", "exact", 800, 40, 115, 4, 2000),
        ("2026-12-10", "100001", "测试店一", "C_LOSS", "手动-P1-20260901",
         "T_BLEED_ZERO", "close_match", 100, 20, 30, 0, 0),
        ("2026-12-10", "100001", "测试店一", "C_LOSS", "手动-P1-20260901",
         "T_BAD1", "broad", 200, 30, 70, 1, 70),
        ("2026-12-10", "100001", "测试店一", "C_DEADLOSS", "手动-P1-20260901b",
         "T_DEADLOSS", "phrase", 300, 40, 100, 0, 0),
        ("2026-12-10", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "T_HARVEST1", "close_match", 200, 10, 20, 2, 100),
        ("2026-12-10", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "T_HARVEST2", "broad", 100, 6, 10, 1, 100),
        ("2026-12-10", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "T_HARVEST3", "loose_match", 150, 15, 40, 1, 100),
        ("2026-12-10", "100001", "测试店一", "C_AUTO", "自动-P1-20261101",
         "T_EXISTING", "phrase", 100, 8, 15, 3, 150),
        ("2026-12-10", "100002", "测试店二", "C_EST", "自动-P5-20261101",
         "T_EST", "broad", 80, 8, 12, 0, 0),
        # 最新日期行（0 花费）：把本地数据最新日期抬到 2026-12-20
        ("2026-12-20", "100001", "测试店一", "C_WIN", "手动-精准-P1-20261101",
         "T_LATEST", "exact", 5, 0, 0, 0, 0),
        # 窗口外：不应计入
        ("2026-12-05", "100001", "测试店一", "C_LOSS", "手动-P1-20260901",
         "T_OLD", "close_match", 500, 100, 500, 0, 0),
    ]
    for t in terms:
        conn.execute(
            "INSERT INTO ad_search_terms_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (t[0], t[1], t[2], t[3], t[4], t[5], t[6], t[7], t[8], t[9], t[10], t[11],
             "A1", "M1"),
        )
    conn.commit()
    return conn


def make_cache():
    cache_dir = tempfile.mkdtemp(prefix="sf_wq_cache_")

    def write(shop, start, end, gen, by_parent):
        data = {
            "ok": True,
            "generated_at": gen,
            "by_parent": by_parent,
            "total": sum(len(v) for v in by_parent.values()),
        }
        path = os.path.join(cache_dir, f"board_campaign_details_{shop}_{start}_{end}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)

    def camp(cid, parent, name, state="enabled", budget=10.0, shared=False,
             imp=100, clicks=10, cost=0.0, orders=0, sales=0.0, pcount=1,
             tlabel="手动", ttype="manual"):
        return {
            "campaign_id": cid, "parent_sku": parent, "name": name, "state": state,
            "daily_budget": budget, "shared": shared, "parent_count": pcount,
            "impressions": imp, "clicks": clicks, "ad_cost": cost, "ad_orders": orders,
            "ad_sales": sales, "type_label": tlabel, "targeting_type": ttype,
        }

    write("100001", "2026-11-25", "2026-12-24", "2026-12-24T10:00:00", {
        "P1": [
            camp("C_WIN", "P1", "手动-精准-P1-20261101", budget=10.0, imp=1000),
            camp("C_LOSS", "P1", "手动-P1-20260901", budget=20.0, imp=100),
            camp("C_DEADLOSS", "P1", "手动-P1-20260901b", budget=15.0, imp=200),
            camp("C_ZERO", "P1", "自动-P1-20261001", budget=5.0, imp=0, tlabel="自动",
                 ttype="auto"),
            camp("C_RECENT", "P1", "自动-P1-20261220", budget=5.0, imp=0, tlabel="自动",
                 ttype="auto"),
            camp("C_SHARED", "P1", "组合-20260101", budget=5.0, imp=0, shared=True,
                 pcount=3),
            camp("C_PAUSED", "P1", "自动-P1-20260101", state="paused", budget=5.0, imp=0,
                 tlabel="自动", ttype="auto"),
            camp("C_AUTO", "P1", "自动-P1-20261101", budget=30.0, imp=3000, tlabel="自动",
                 ttype="auto"),
        ],
        "P2": [
            camp("C_WIN_P2", "P2", "手动-精准-P2-20261101", budget=10.0, imp=900),
        ],
    })
    # S2 活动明细周期 40 天（<60），无日期且 0 曝光的活动应被跳过
    write("100002", "2026-11-15", "2026-12-24", "2026-12-24T09:00:00", {
        "P3": [
            camp("C_S2_WIN", "P3", "手动-精准-P3-20261101", budget=10.0, imp=800),
            camp("C_NODATE", "P3", "自动-老活动", budget=5.0, imp=0, tlabel="自动",
                 ttype="auto"),
        ],
        "P5": [
            camp("C_EST", "P5", "自动-P5-20261101", budget=10.0, imp=50, tlabel="自动",
                 ttype="auto"),
        ],
    })
    return cache_dir


CONN = make_db()
RO = ReadOnlyConn(CONN)
CACHE = make_cache()
RESULT = wq.build_queue(today=TODAY, limit=20, conn=RO, cache_dir=CACHE)

print("=" * 78)
print("v2.31 验收：每周预筛队列（只读）")
print("=" * 78)

print("\n[1] 窗口与数据源")
win = RESULT["window"]
check("窗口起点 = 数据截止日 - 13 天", win["start"] == WIN_START, win["start"])
check("窗口终点 = min(today-3, 数据最新日期)", win["end"] == WIN_END, win["end"])
check("窗口按数据截止日截断并在说明里提示", "已按数据截止日截断" in win["note"], win["note"])
check("只读标记为 True", RESULT["readonly"] is True)
check("全部 SQL 都是 SELECT", set(RO.statements) <= {"SELECT"}, str(set(RO.statements)))
win2 = wq.resolve_window(CONN, today=datetime.date(2026, 12, 23), days=7, attribution_days=3)
check("数据够新时不截断（D-16 ~ D-3）", win2["end"] == "2026-12-20" and win2["start"] == "2026-12-14",
      f"{win2['start']}~{win2['end']}")
check("数据够新时说明里没有截断提示", "截断" not in win2["note"], win2["note"])

print("\n[2] 缓存选择与毛利口径")
check("跳过 metrics 为空的最新缓存、跳过 2 天短周期缓存",
      RESULT["sources"]["board_cache_shops"] == 2, str(RESULT["sources"]["board_cache_shops"]))
bm = RESULT["sources"]["board_meta"]
check("选中的是 14 天缓存", bm["100001"]["period_start"] == "2026-12-01"
      and bm["100001"]["period_end"] == "2026-12-14" and bm["100001"]["period_days"] == 14,
      json.dumps(bm.get("100001"), ensure_ascii=False))
check("活动明细缓存覆盖 2 家店铺", RESULT["sources"]["campaign_details_shops"] == 2)

bleeding = RESULT["bleeding_terms"]
bmap = {r["search_term"]: r for r in bleeding["rows"]}

print("\n[3] 失血搜索词")
check("失血词共 4 条", bleeding["total"] == 4, str(bleeding["total"]))
check("窗口外的 T_OLD 不计入", "T_OLD" not in bmap)
z = bmap.get("T_BLEED_ZERO", {})
check("0 单且花费 = 1 倍毛利 → 列入 zero_order",
      z.get("kind") == "zero_order" and abs(z.get("spend_ratio", 0) - 1.0) < 1e-6,
      json.dumps(z, ensure_ascii=False)[:160])
check("单件毛利取缓存 300/10 = 30", z.get("unit_profit") == 30.0 and z.get("unit_profit_estimated") is False)
check("目标 ACOS = 毛利率 30% × 0.65 = 0.195", abs(z.get("target_acos", 0) - 0.195) < 1e-6,
      str(z.get("target_acos")))
bs = bmap.get("T_BAD1", {})
check("1 单且 ACOS 爆表、花费 ≥ 2 倍毛利 → bad_single_order",
      bs.get("kind") == "bad_single_order" and abs(bs.get("spend_ratio", 0) - 70 / 30) < 1e-3,
      json.dumps(bs, ensure_ascii=False)[:160])
dl = bmap.get("T_DEADLOSS", {})
check("0 单且花费 3.33 倍毛利 → zero_order", dl.get("kind") == "zero_order"
      and abs(dl.get("spend_ratio", 0) - 100 / 30) < 1e-3)
est = bmap.get("T_EST", {})
check("无毛利缓存的父体按 售价 50×25% = 12.5 估算并标记",
      est.get("unit_profit_estimated") is True and abs(est.get("unit_profit", 0) - 12.5) < 1e-6,
      json.dumps(est, ensure_ascii=False)[:160])
check("0 单花费 0.96 倍毛利（≥0.8）→ 列入", est.get("kind") == "zero_order")
check("失血词按 花费/毛利 从高到低排序",
      [r["search_term"] for r in bleeding["rows"]] == ["T_DEADLOSS", "T_BAD1", "T_BLEED_ZERO", "T_EST"],
      str([r["search_term"] for r in bleeding["rows"]]))
check("1 单 ACOS 0.4 但花费不足 2 倍毛利的 T_HARVEST3 不判失血", "T_HARVEST3" not in bmap)
check("估算毛利有 warning 提示", any("1 条搜索词按 售价×25% 估算毛利" in w for w in RESULT["warnings"]),
      str(RESULT["warnings"]))

winners = RESULT["budget_winners"]
wmap = {r["campaign_id"]: r for r in winners["rows"]}

print("\n[4] 预算受限赢家")
check("赢家共 3 个", winners["total"] == 3, str(winners["total"]))
cw = wmap.get("C_WIN", {})
check("ACOS ≤ 目标 且 预算消耗 ≥ 80% → 列入",
      abs(cw.get("acos", 0) - 0.08) < 1e-6 and abs(cw.get("utilization", 0) - 120 / 140) < 1e-3,
      json.dumps(cw, ensure_ascii=False)[:200])
check("父体 TACOS 达标 → tacos_ok=True", cw.get("tacos_ok") is True)
check("父体 TACOS 超标 → tacos_ok=False（先别加预算）",
      wmap.get("C_WIN_P2", {}).get("tacos_ok") is False
      and wmap.get("C_S2_WIN", {}).get("tacos_ok") is False)
check("预算没打满的活动（C_AUTO 20%）不列入", "C_AUTO" not in wmap)
check("亏损活动（C_LOSS ACOS 143%）不列入", "C_LOSS" not in wmap)
check("共享活动即使达标也不列入", all(not r.get("campaign_id", "").startswith("C_SHARED") for r in winners["rows"]))

dead = RESULT["dead_campaigns"]
dmap = {r["campaign_id"]: r for r in dead["rows"]}

print("\n[5] 死活动")
check("死活动共 2 条（0 曝光 1 条）",
      dead["total"] == 2 and dead["no_exposure_total"] == 1,
      f"{dead['total']} / {dead['no_exposure_total']}")
check("30 天 0 曝光 → no_exposure",
      dmap.get("C_ZERO", {}).get("kind") == "no_exposure"
      and dmap.get("C_ZERO", {}).get("reason") == "30 天 0 曝光",
      json.dumps(dmap.get("C_ZERO"), ensure_ascii=False)[:160])
check("近期新建（活动名日期在 30 天内）0 曝光不判死", "C_RECENT" not in dmap)
check("共享活动不判死", "C_SHARED" not in dmap)
check("已暂停活动不判死", "C_PAUSED" not in dmap)
check("无日期且缓存周期 <60 天的 0 曝光活动不判死", "C_NODATE" not in dmap)
cd = dmap.get("C_DEADLOSS", {})
check("14 天 0 单且花费 ≥ 2 倍毛利 → loss_making",
      cd.get("kind") == "loss_making" and cd.get("spend") == 100.0,
      json.dumps(cd, ensure_ascii=False)[:200])
check("父体 TACOS 达标时标 tacos_protect 不直接关", cd.get("tacos_protect") is True)
check("loss_making 排在 no_exposure 前面", dead["rows"][0]["kind"] == "loss_making")
check("花费未到 2 倍毛利的 C_EST 不判死", "C_EST" not in dmap)

harvest = RESULT["harvest_terms"]
hmap = {r["search_term"]: r for r in harvest["rows"]}

print("\n[6] 待收割新词")
check("待收割共 2 条", harvest["total"] == 2, str(harvest["total"]))
check("非 Exact 出单 ≥ 2 单 → 列入", hmap.get("T_HARVEST1", {}).get("ad_orders") == 2
      and hmap.get("T_HARVEST1", {}).get("match_type") == "close_match")
check("1 单且 ACOS 0.1 ≤ 目标×1.2 → 列入", "T_HARVEST2" in hmap)
check("1 单且 ACOS 0.4 爆表 → 不列入", "T_HARVEST3" not in hmap)
check("同店已有 Exact 同词 → 不列入", "T_EXISTING" not in hmap)
check("Exact 自身不列入", all(r["match_type"] != "exact" for r in harvest["rows"]))
check("失血词里 1 单爆表的 T_BAD1 不进收割", "T_BAD1" not in hmap)

tacos = RESULT["tacos_watch"]
tmap = {r["parent_sku"]: r for r in tacos["rows"]}

print("\n[7] TACOS 观察")
check("观察共 3 条", tacos["total"] == 3, str(tacos["total"]))
check("ACOS 超标但 TACOS 达标、自然占比 ≥40% → protect",
      tmap.get("P1", {}).get("kind") == "protect", json.dumps(tmap.get("P1"), ensure_ascii=False)[:200])
check("ACOS ≤ 目标×0.6 且自然占比 ≥70% → harvest_only",
      tmap.get("P4", {}).get("kind") == "harvest_only", json.dumps(tmap.get("P4"), ensure_ascii=False)[:200])
check("TACOS 与 ACOS 都超标 → tacos_bad",
      tmap.get("P2", {}).get("kind") == "tacos_bad", json.dumps(tmap.get("P2"), ensure_ascii=False)[:200])
check("无毛利缓存的 P5 不进 TACOS 观察", "P5" not in tmap)
check("观察按广告花费从高到低排序",
      [r["parent_sku"] for r in tacos["rows"]] == ["P2", "P1", "P4"],
      str([r["parent_sku"] for r in tacos["rows"]]))

print("\n[8] 参数与边界")
r_s2 = wq.build_queue(shop_id="100002", today=TODAY, limit=20, conn=CONN, cache_dir=CACHE)
check("按店铺筛选：只保留 S2 的失血词",
      r_s2["bleeding_terms"]["total"] == 1
      and r_s2["bleeding_terms"]["rows"][0]["search_term"] == "T_EST",
      str(r_s2["bleeding_terms"]["total"]))
check("按店铺筛选：赢家 / 死活动 / 收割 / 观察条数正确",
      r_s2["budget_winners"]["total"] == 1 and r_s2["dead_campaigns"]["total"] == 0
      and r_s2["harvest_terms"]["total"] == 0 and r_s2["tacos_watch"]["total"] == 0,
      json.dumps(r_s2["summary"], ensure_ascii=False))
r_lim = wq.build_queue(today=TODAY, limit=1, conn=CONN, cache_dir=CACHE)
check("limit 截断展示条数但 total 保持完整",
      r_lim["bleeding_terms"]["total"] == 4 and len(r_lim["bleeding_terms"]["rows"]) == 1
      and r_lim["dead_campaigns"]["total"] == 2 and len(r_lim["dead_campaigns"]["rows"]) == 1)
r_over = wq.build_queue(today=TODAY, limit=20, target_acos=0.5, conn=CONN, cache_dir=CACHE)
check("目标 ACOS 覆盖生效（P1 protect 不再成立，观察剩 harvest_only 1 条）",
      r_over["tacos_watch"]["total"] == 1
      and r_over["tacos_watch"]["rows"][0]["parent_sku"] == "P4",
      json.dumps(r_over["tacos_watch"]["rows"][0] if r_over["tacos_watch"]["rows"] else {},
                 ensure_ascii=False)[:160])
check("阈值块回传覆盖后的 target_acos", r_over["thresholds"]["target_acos_override"] == 0.5)
r_empty = wq.build_queue(today=TODAY, limit=20, conn=CONN, cache_dir=tempfile.mkdtemp())
check("没有活动明细缓存时给出 warning 且赢家/死活动为空",
      any("未找到本地活动明细缓存" in w for w in r_empty["warnings"])
      and r_empty["budget_winners"]["total"] == 0 and r_empty["dead_campaigns"]["total"] == 0,
      str(r_empty["warnings"]))
check("活动明细缓存不足 13 家时给出覆盖提示",
      any("活动明细缓存覆盖 2 家店铺" in w for w in RESULT["warnings"]), str(RESULT["warnings"]))
check("summary 汇总与各块 total 一致",
      RESULT["summary"]["bleeding_terms"] == bleeding["total"]
      and RESULT["summary"]["budget_winners"] == winners["total"]
      and RESULT["summary"]["dead_campaigns"] == dead["total"]
      and RESULT["summary"]["dead_no_exposure"] == dead["no_exposure_total"]
      and RESULT["summary"]["harvest_terms"] == harvest["total"]
      and RESULT["summary"]["tacos_watch"] == tacos["total"])

print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(1 if FAIL else 0)
