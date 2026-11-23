# -*- coding: utf-8 -*-
"""v2.14 验收测试：广告组合（列表 / 移动 / 移除）。

只测纯逻辑，不碰网络（把 ``sf.post_form`` / ``sf.post_json`` 换成本地假函数）：
  1. ``_as_id_list`` 各种入参归一化（列表 / 逗号串 / 中文逗号 / 去重）
  2. 组合列表解析（脏数据跳过、缺名字用 ID 兜底）
  3. 移动：全成功 / 部分失败 / 全部失败 / 网关报错 / 网络异常
  4. 空入参不调用接口
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

import core.portfolio as pf  # noqa: E402

OK = FAIL = 0


def check(name, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [PASS] {name} {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


print("=" * 78)
print("v2.14 验收：广告组合")
print("=" * 78)

# ---------------------------------------------------------------- 1. ID 归一化
print("\n[1] 活动 ID 归一化")
check("列表", pf._as_id_list(["1", "2"]) == ["1", "2"])
check("逗号串", pf._as_id_list("1,2,3") == ["1", "2", "3"])
check("中文逗号", pf._as_id_list("1，2") == ["1", "2"])
check("去重保序", pf._as_id_list(["2", "1", "2"]) == ["2", "1"])
check("数字转字符串", pf._as_id_list([111, 222]) == ["111", "222"])
check("空串 → 空列表", pf._as_id_list("") == [])
check("None → 空列表", pf._as_id_list(None) == [])
check("混合空格", pf._as_id_list([" 1 ", "", "2"]) == ["1", "2"])

# ---------------------------------------------------------------- 2. 组合列表
print("\n[2] 组合列表解析")
_orig_post_json = pf.sf.post_json


def _fake_post_json(path, body, base=None, **kw):
    return {
        "code": 0,
        "data": [
            {"portfolioId": "111", "portfolioName": "手动广告组"},
            {"portfolioId": "222", "portfolioName": ""},          # 缺名字 → 用 ID
            {"portfolioName": "没有 ID"},                          # 缺 ID → 跳过
            "脏数据",                                              # 非 dict → 跳过
            {"portfolioId": 333, "portfolioName": "数字 ID"},
        ],
    }


pf.sf.post_json = _fake_post_json
lst = pf.list_portfolios("560591")
check("只保留有 ID 的", len(lst) == 3, str(lst))
check("正常组合", lst[0] == {"portfolio_id": "111", "portfolio_name": "手动广告组"})
check("缺名字用 ID 兜底", lst[1]["portfolio_name"] == "222")
check("数字 ID 转字符串", lst[2]["portfolio_id"] == "333")
pf.sf.post_json = _orig_post_json

# ---------------------------------------------------------------- 3. 移动
print("\n[3] 移动结果解析")
_orig_post_form = pf.sf.post_form
CALLS = []


def _set_move_resp(resp=None, exc=None):
    def _fake(url, body, **kw):
        CALLS.append({"url": url, "body": body})
        if exc:
            raise exc
        return resp
    return _fake


# 3.1 全部成功：data 为 None
pf.sf.post_form = _set_move_resp({"code": 0, "msg": "", "data": None})
CALLS.clear()
r = pf.move_campaigns("560591", ["111", "222"], "999")
check("全成功 ok=True", r["ok"] is True, str(r))
check("全成功 moved=2", r["moved"] == 2)
check("全成功无失败", r["failed_ids"] == [])
check("campaignIds 逗号拼接", CALLS[0]["body"]["campaignIds"] == "111,222", str(CALLS[0]["body"]))
check("portfolioId 正确", CALLS[0]["body"]["portfolioId"] == "999")
check("shopId 正确", CALLS[0]["body"]["shopId"] == "560591")
check("type 默认 sp", CALLS[0]["body"]["type"] == "sp")
check("走普通网关", CALLS[0]["url"].endswith("/api/portfolio/movePortFolioData.json"), CALLS[0]["url"])

# 3.2 部分失败：data 是失败 ID 数组
pf.sf.post_form = _set_move_resp({"code": 0, "msg": "", "data": ["222"]})
r = pf.move_campaigns("560591", ["111", "222"], "999")
check("部分失败 ok=True（有成功）", r["ok"] is True, str(r))
check("部分失败 moved=1", r["moved"] == 1)
check("部分失败列出失败 ID", r["failed_ids"] == ["222"], str(r["failed_ids"]))
check("部分失败提示含成功/失败", "成功 1" in r["message"] and "失败 1" in r["message"], r["message"])

# 3.3 全部失败
pf.sf.post_form = _set_move_resp({"code": 0, "msg": "", "data": ["111", "222"]})
r = pf.move_campaigns("560591", ["111", "222"], "999")
check("全失败 ok=False", r["ok"] is False, str(r))
check("全失败 moved=0", r["moved"] == 0)

# 3.4 网关报错
pf.sf.post_form = _set_move_resp({"code": 160000, "msg": "广告活动不存在", "data": None})
r = pf.move_campaigns("560591", ["111"], "999")
check("网关报错 ok=False", r["ok"] is False)
check("网关报错带原文", "广告活动不存在" in r["message"], r["message"])

# 3.5 网络异常
pf.sf.post_form = _set_move_resp(exc=RuntimeError("boom"))
r = pf.move_campaigns("560591", ["111"], "999")
check("网络异常 ok=False", r["ok"] is False)
check("网络异常提示", "调用赛狐失败" in r["message"], r["message"])

# 3.6 空入参不发请求
CALLS.clear()
pf.sf.post_form = _set_move_resp({"code": 0, "data": None})
r = pf.move_campaigns("560591", [], "999")
check("空入参不发请求", len(CALLS) == 0, str(CALLS))
check("空入参 ok=False", r["ok"] is False)

# ---------------------------------------------------------------- 4. 移除
print("\n[4] 移除组合")
CALLS.clear()
pf.sf.post_form = _set_move_resp({"code": 0, "msg": "", "data": None})
r = pf.remove_from_portfolio("560591", ["111"])
check("移除成功", r["ok"] is True and r["moved"] == 1, str(r))
check("移除走 remove 接口", CALLS[0]["url"].endswith("/api/portfolio/removePortFolioData.json"), CALLS[0]["url"])
check("移除不传 portfolioId", "portfolioId" not in CALLS[0]["body"], str(CALLS[0]["body"]))

pf.sf.post_form = _orig_post_form

print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(0 if FAIL == 0 else 1)
