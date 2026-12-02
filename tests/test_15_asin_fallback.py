# -*- coding: utf-8 -*-
"""v2.19 验收测试：搜索词 ASIN 兜底（活动名 → 父 SKU → 本地商品库）。

背景：赛狐的「广告 → 广告商品」映射接口（multiple/adProduct/getAdProductList）
2026-12 起对任何店铺都返回 code=360000，搜索词报表里的 asin/msku 恒为 null，
手动广告模块因此建不出活动。兜底思路是用活动名反查父 SKU，再到本地商品库拿子体。

这里把推断规则锁死，重点防「认错」而不是「认不出」——投错 ASIN 是要花钱的：
  1. 活动名开头的 SKU 能认出来（下划线 / 连字符 / 空格分隔）
  2. 取最左命中的片段，tt8 不能抢 tt80
  3. SKU 自带连字符时（YK-2UVC-TQ72）先按 `-` 拼回再比
  4. 纯数字片段只在首位才算（活动名里的日期 2025/8/26 会切出 2025、26，
     而库里真有 `12`/`309` 这类纯数字父 SKU，放行就会投错商品）
  5. 赛狐复制出来的垃圾名（`4元组 2025/8/26 11:49:46.370`）认不出就返回空
  6. 只有「父体唯一子体」的活动才回填 ASIN，多子体不猜
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

import core.sync_service as ss  # noqa: E402
from core.sync_service import infer_parent_sku, infer_asin_map  # noqa: E402

OK = FAIL = 0


def check(name, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [PASS] {name} {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def _idx(*skus):
    """造一个 ``父SKU(小写) → 商品`` 索引，子体数由 sku 后缀决定。"""
    out = {}
    for s in skus:
        kids = [{"msku": f"{s}-A", "asin": f"B0{s.upper()[:8]}"}]
        out[s.lower()] = {"parent_sku": s, "children": kids}
    return out


# ---------------------------------------------------------------------------
print("[1] 常见活动名：SKU 在最前面")
# ---------------------------------------------------------------------------
IDX = _idx("tt80", "tt8", "lyl296", "hab068", "HUA343", "12", "309", "YK-2UVC-TQ72")

CASES = [
    ("tt80_高尔夫练习毯_高客单_20261014", "tt80"),
    ("tt80-高尔夫练习毯 中客单_手动_金網_精准匹配_20261202", "tt80"),
    ("lyl296-首饰盒_手动_ジュエリーボックス_精准匹配_20261202", "lyl296"),
    ("hab068 铁丝网围栏_自动_20261120", "hab068"),
    ("HUA343-绳子_手动_ぼーとアンカーロープ_精准匹配_20261202", "HUA343"),
    ("tt8_测试_20261014", "tt8"),
]
for name, want in CASES:
    got = infer_parent_sku(name, IDX)
    check(f"认出 {want}", got == want, f"-> {got!r}")


# ---------------------------------------------------------------------------
print("[2] 最左优先：tt8 不能抢 tt80")
# ---------------------------------------------------------------------------
# 索引里 tt8 和 tt80 都存在，活动名 tt80 必须解析成 tt80
check("tt80 优先于 tt8", infer_parent_sku("tt80_品名_20261014", IDX) == "tt80")
# 反过来 tt8 的活动名也必须是 tt8
check("tt8 精确命中", infer_parent_sku("tt8_品名_20261014", IDX) == "tt8")


# ---------------------------------------------------------------------------
print("[3] SKU 自带连字符：先按 - 拼回")
# ---------------------------------------------------------------------------
check("YK-2UVC-TQ72 不被切碎",
      infer_parent_sku("YK-2UVC-TQ72-火钳_手动_螃蟹夹子_精准匹配_20261202", IDX)
      == "YK-2UVC-TQ72")


# ---------------------------------------------------------------------------
print("[4] 纯数字片段：只有首位才算（防日期误匹配）")
# ---------------------------------------------------------------------------
# 库里真有 12 / 309 这种纯数字父 SKU
check("首位数字 SKU 可识别", infer_parent_sku("309_产品名_20261014", IDX) == "309")
check("首位数字 SKU 可识别(12)", infer_parent_sku("12_折叠桌_20261014", IDX) == "12")
# 日期里的 2025 / 26 不能被当成 SKU
check("日期不误判",
      infer_parent_sku("4元组 2025/8/26 11:49:46.370_手动_ichiban_精准匹配_20261202", IDX) == "")
check("复制时间戳不误判",
      infer_parent_sku("多个sku 16仅降低 2025/6/26 11:14:47.345_手动_車止め_精准匹配_20261202", IDX) == "")


# ---------------------------------------------------------------------------
print("[5] 认不出就返回空，绝不瞎猜")
# ---------------------------------------------------------------------------
check("无关活动名", infer_parent_sku("完全无关的活动名", IDX) == "")
check("空名", infer_parent_sku("", IDX) == "")
check("None", infer_parent_sku(None, IDX) == "")
check("空索引", infer_parent_sku("tt80_品名", {}) == "")
check("SKU 不在库里", infer_parent_sku("zzz999_品名_20261014", IDX) == "")


# ---------------------------------------------------------------------------
print("[6] 只有「父体唯一子体」才回填 ASIN")
# ---------------------------------------------------------------------------
_FAKE = {
    "tt80": {"parent_sku": "tt80", "children": [
        {"msku": "tt80-A", "asin": "B0AAA00001"},
    ]},
    "lyl296": {"parent_sku": "lyl296", "children": [
        {"msku": "lyl296-A", "asin": "B0BBB00001"},
        {"msku": "lyl296-B", "asin": "B0BBB00002"},
    ]},
}
_orig = ss._sku_index
ss._sku_index = lambda shop_id: _FAKE          # 不碰数据库
try:
    got = infer_asin_map("563248", {
        "c1": "tt80_高尔夫练习毯_20261014",       # 唯一子体 → 回填
        "c2": "lyl296-首饰盒_手动_20261202",      # 6 子体 → 不猜
        "c3": "认不出的活动名",                    # 认不出 → 跳过
    })
    check("唯一子体回填", got.get("c1") == {"asin": "B0AAA00001", "msku": "tt80-A"}, f"-> {got.get('c1')}")
    check("多子体不猜", "c2" not in got, f"-> keys={sorted(got)}")
    check("认不出不填", "c3" not in got)
    check("只回填 1 条", len(got) == 1, f"-> {len(got)}")

    ss._sku_index = lambda shop_id: {}
    check("索引为空返回空", infer_asin_map("563248", {"c1": "tt80_品名"}) == {})
finally:
    ss._sku_index = _orig


print()
print(f"结果：PASS {OK}  FAIL {FAIL}")
sys.exit(1 if FAIL else 0)
