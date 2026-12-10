# -*- coding: utf-8 -*-
"""临时工具：把某个店铺的活动名打出来，用于校准「活动名 → 品名」的解析规则。

用法：python tools/dump_campaign_names.py 563248
"""
from __future__ import annotations

import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import database as db  # noqa: E402
from core import sellfox_client as sf  # noqa: E402


def main() -> None:
    shop_id = sys.argv[1] if len(sys.argv) > 1 else ""
    if not shop_id:
        print("用法: dump_campaign_names.py <shop_id>")
        return
    shop = db.get_shop(shop_id) or {}
    acc = str(shop.get("account_id") or "")
    end = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    start = (datetime.date.today() - datetime.timedelta(days=60)).isoformat()
    ctx = sf.use_account(acc) if acc else None
    if ctx:
        ctx.__enter__()
    try:
        camps = sf.fetch_all_campaigns(
            shop_id, start, end, status_list=["enabled", "paused", "archived"]
        )
    finally:
        if ctx:
            ctx.__exit__(None, None, None)
    print(f"活动数 {len(camps)}")
    for c in camps[:60]:
        print(f"{c.get('state','?'):9s} {c.get('campaignId','')}  {c.get('name','')}")


if __name__ == "__main__":
    main()
