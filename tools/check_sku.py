# -*- coding: utf-8 -*-
"""核查单个父 SKU 的「出单量」到底从哪来（排障用）。

用户报「这个品明明出过单，工具却显示 0」时，跑这一条命令就能把三份数据摆在一起：

1. 本地库里的父 ASIN / 子体映射（决定报表行能不能对上父 SKU）
2. 赛狐产品分析的父 ASIN 行（销量 / 订单 / 取消单 / 花费）
3. 赛狐订单接口里这些子 ASIN 的真实订单（含订单号、下单时间、订单状态）

最常见的结论是：订单被买家取消了 —— 亚马逊口径下取消单不计入销量，
报表 ``productTotalNumThis=0``，只在 ``cancelOrderNumThis`` 里留 1。
工作台现在会在「出单数量」旁边标「取消 N」，就是这个原因。

用法::

    venv\\Scripts\\python.exe tools\\check_sku.py 563248 tt1
    venv\\Scripts\\python.exe tools\\check_sku.py 563248 tt1 2026-11-01 2026-11-23
"""

from __future__ import annotations

import datetime
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

from core import database as db                      # noqa: E402
from core import product_sales as ps                 # noqa: E402
from core import sellfox_client as sf                # noqa: E402

#: 订单列表接口（赛狐「订单」模块，和产品分析同属普通 web 网关）
ORDER_URL = "https://www.sellfox.com/api/gw/sellfox/sellfox-stats/sellfox/order/pageList"


def fetch_orders(shop_id: str, asin: str, start: str, end: str, max_pages: int = 5):
    """按 ASIN 精确查区间内的订单（含已取消）。"""
    out = []
    for page in range(1, max_pages + 1):
        body = {
            "dateType": "purchase",
            "dateStart": start,
            "dateEnd": end,
            "searchType": "asin",
            "searchContent": asin,
            "searchMode": "exact",
            "pageSize": 100,
            "pageNo": page,
            "isHistory": 0,
            "unlimitedTime": True,
            "devIds": "",
            "currency": "",
            "refundOrder": "",
            "returnOrder": "",
            "replaceOrder": "",
            "promotion": "",
            "shopIdList": [shop_id],
        }
        data = sf.post_json(ORDER_URL, body, timeout=60).get("data") or {}
        rows = data.get("rows") or []
        out.extend(rows)
        if len(rows) < 100:
            break
    return out


def report_row(shop_id: str, asin: str, start: str, end: str, asin_type: int = 2):
    """取产品分析里该 ASIN 的那一行（asin_type=2 父体 / 1 子体）。"""
    body = dict(ps._BODY_TMPL)
    body.update(startDate=start, endDate=end, asinType=asin_type,
                shopIdList=[shop_id], pageNo=1, pageSize=1000)
    resp = sf.post_json(ps._REPORT_PATH, body, base=ps.WEB_API, timeout=60)
    rows = ((resp.get("data") or {}).get("page") or {}).get("rows") or []
    for row in rows:
        if str(row.get("asin") or "").strip().upper() == asin.upper():
            return row
    return None


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2

    shop_id = sys.argv[1]
    parent_sku = sys.argv[2]
    if len(sys.argv) >= 5:
        start, end = sys.argv[3], sys.argv[4]
    else:
        start, end = ps.resolve_range(365)

    print("=" * 78)
    print(f"核查 店铺 {shop_id} / 父 SKU {parent_sku} / 区间 {start} ~ {end}")
    print("=" * 78)

    shop = db.get_shop(shop_id) or {}
    acc = shop.get("account_id") or ""
    ctx = sf.use_account(acc) if acc else None

    def run():
        # ---- 1. 本地映射
        conn = db.get_conn()
        rows = conn.execute(
            "SELECT asin, parent_asin, msku, parent_sku FROM products "
            "WHERE shop_id=? AND lower(parent_sku)=lower(?)",
            (shop_id, parent_sku),
        ).fetchall()
        if not rows:
            print(f"[!] 本地库没有 shop_id={shop_id} parent_sku={parent_sku} 的商品记录")
            return 1
        parent_asins = {r["parent_asin"] for r in rows if r["parent_asin"]}
        print(f"\n[1] 本地映射：{len(rows)} 个子体，父 ASIN = {sorted(parent_asins)}")
        for r in rows:
            print(f"    {r['asin']}  {r['msku']}")

        # ---- 2. 产品分析报表（父体维度）
        print("\n[2] 赛狐产品分析（父 ASIN 维度）")
        for pa in sorted(parent_asins):
            row = report_row(shop_id, pa, start, end, asin_type=2)
            if not row:
                print(f"    {pa}: 报表里没有这一行（无流量 / 未上架 / 店铺无权限）")
                continue
            print(f"    {pa}: 销量 {row.get('productTotalNumThis')} 件 · "
                  f"订单 {row.get('orderNumThis')} 单 · "
                  f"取消 {row.get('cancelOrderNumThis')} 单 · "
                  f"广告花费 ¥{row.get('adCostThis')} · "
                  f"会话 {row.get('sessionsThis')}")

        # ---- 3. 订单明细（子体维度，含已取消）
        print("\n[3] 赛狐订单明细（按子 ASIN 精确查，含已取消）")
        sold = cancelled = 0
        for r in rows:
            asin = r["asin"]
            orders = fetch_orders(shop_id, asin, start, end)
            if not orders:
                print(f"    {asin}: 区间内 0 笔订单")
                continue
            for o in orders:
                items = o.get("orderItemVoList") or []
                qty = sum(int(it.get("quantityOrdered") or 0)
                          for it in items if it.get("asin") == asin)
                status = o.get("orderStatus") or ""
                if status == "Canceled":
                    cancelled += 1
                else:
                    sold += qty
                print(f"    {asin}: {o.get('amazonOrderId')}  "
                      f"下单 {o.get('purchaseDate')}  状态 {status}  数量 {qty}")

        # ---- 4. 结论
        print("\n[4] 结论")
        print(f"    有效销量 {sold} 件 · 已取消 {cancelled} 笔")
        if sold == 0 and cancelled > 0:
            print("    → 有订单但被买家取消。亚马逊口径下取消单不计入销量，")
            print("      所以工作台显示 0 单是对的，现在会在旁边标「取消 N」。")
        elif sold > 0:
            print("    → 区间内确实有成交，工作台应显示对应件数。")
        else:
            print("    → 区间内确实没有任何订单。")
        return 0

    if ctx:
        with ctx:
            return run()
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
