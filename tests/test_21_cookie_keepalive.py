# -*- coding: utf-8 -*-
"""v2.27 验收测试：多账号登录态巡检（cookie_keepalive）。

只测逻辑与调度，不碰网络、不碰真实账号池：
  1. 间隔夹取（下限 / 上限 / 非法值）
  2. 单次探测的四种结果（正常 / 过期 / 无权限 / 网络异常）
  3. 账号不存在时的降级
  4. 多账号**并行**探测（总耗时接近单个，不是累加）
  5. 账号隔离（每个线程用自己的 Cookie，不串号）
  6. 一轮巡检的汇总计数与写回
  7. 连续正常次数（ok_streak）与失效归零
  8. 历史记录上限 60 条
  9. 「连续正常多久」换算
 10. 开关与间隔配置
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

from core import sellfox_client as sf  # noqa: E402
from core import cookie_keepalive as ka  # noqa: E402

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
# 隔离：账号池指向临时文件，绝不碰真实的 config/sf_cookies.json
# ---------------------------------------------------------------------------
TMP = Path(tempfile.mkdtemp(prefix="ka_test_"))
sf.COOKIE_FILE = str(TMP / "sf_cookies.json")


def write_store(accounts, active=""):
    store = {"_version": 2, "active": active or (accounts[0]["id"] if accounts else ""),
             "accounts": accounts}
    Path(sf.COOKIE_FILE).write_text(
        json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    return store


def read_store():
    return json.loads(Path(sf.COOKIE_FILE).read_text(encoding="utf-8"))


def make_accounts(n=4, with_cookie=True):
    out = []
    for i in range(1, n + 1):
        out.append({
            "id": f"acc_{i}",
            "label": f"账号{i}",
            "cookies": {"sf_u": f"token-{i}"} if with_cookie else {},
            "shops": [{"shop_id": f"10000{i}", "shop_name": f"店铺{i}"}],
            "created_at": "2026-12-01T00:00:00",
            "updated_at": "2026-12-01T00:00:00",
        })
    return out


# 打桩：默认返回 code=0（登录正常）
_orig_post_json = sf.post_json
_calls = []


def fake_post_json(path, body, base=None, timeout=60, raise_auth=True):
    _calls.append({"path": path, "body": body, "cookie": sf.get_cookie_header()})
    return {"code": 0, "msg": "success", "data": {"list": [], "totalSize": 0}}


print("=" * 78)
print("v2.27 验收：多账号登录态巡检")
print("=" * 78)

# ------------------------------------------------------------- 1. 间隔夹取
print("\n[1] 巡检间隔夹取")
check("默认 30", ka.clamp_interval(None) == 30, str(ka.clamp_interval(None)))
check("非法字符串退回 30", ka.clamp_interval("abc") == 30)
check("低于下限夹到 5", ka.clamp_interval(1) == 5)
check("等于下限保留", ka.clamp_interval(5) == 5)
check("正常值保留", ka.clamp_interval(60) == 60)
check("高于上限夹到 1440", ka.clamp_interval(99999) == 1440)
check("字符串数字可用", ka.clamp_interval("45") == 45)

# ------------------------------------------------------------- 2. 单次探测
print("\n[2] 单次探测的四种结果")
write_store(make_accounts(1, with_cookie=True), active="acc_1")
sf.post_json = fake_post_json
_calls.clear()
r = sf.probe_login()
check("code=0 判为正常", r["alive"] is True, str(r))
check("延迟有值", isinstance(r["latency_ms"], int), f"{r['latency_ms']}ms")
check("探测打的是轻量接口", _calls and _calls[0]["path"] == "commonMultiShop/getCampaignList",
      _calls[0]["path"] if _calls else "no call")
check("只取一行（pageSize=1）", _calls and _calls[0]["body"].get("pageSize") == 1,
      str(_calls[0]["body"]) if _calls else "")


def fake_auth_fail(path, body, base=None, timeout=60, raise_auth=True):
    return {"code": 2001, "msg": "验证失败", "data": None}


sf.post_json = fake_auth_fail
r = sf.probe_login()
check("code=2001 判为过期", r["alive"] is False, str(r))
check("带上原始 msg", r["msg"] == "验证失败", r["msg"])
check("带上原始 code", r["code"] == 2001, str(r["code"]))


def fake_no_perm(path, body, base=None, timeout=60, raise_auth=True):
    return {"code": 360000, "msg": "您没有店铺访问权限", "data": None}


sf.post_json = fake_no_perm
r = sf.probe_login()
check("无权限码不算过期（登录态是好的）", r["alive"] is True, str(r))
check("但保留原始 msg 供排查", r["msg"] == "您没有店铺访问权限", r["msg"])


def fake_network(path, body, base=None, timeout=60, raise_auth=True):
    raise RuntimeError("连接超时")


sf.post_json = fake_network
r = sf.probe_login()
check("网络异常判为「未判定」", r["alive"] is None, str(r))
check("异常信息被截断保留", "超时" in r["msg"], r["msg"])

# 没有 Cookie 时不该发请求
write_store(make_accounts(1, with_cookie=False), active="acc_1")
_calls.clear()
sf.post_json = fake_post_json
r = sf.probe_login()
check("本地无 Cookie 判为未判定", r["alive"] is None, str(r))
check("本地无 Cookie 不发请求", len(_calls) == 0, f"{len(_calls)} 次")

# ------------------------------------------------------------- 3. 账号不存在
print("\n[3] 账号不存在")
r = ka.probe_account("acc_not_exist")
check("返回未判定", r["alive"] is None, str(r))
check("提示账号不存在", "不存在" in r["msg"], r["msg"])

# ------------------------------------------------------------- 4. 并行探测
print("\n[4] 多账号并行探测")
write_store(make_accounts(4), active="acc_1")


def fake_slow(path, body, base=None, timeout=60, raise_auth=True):
    time.sleep(0.3)
    return {"code": 0, "msg": "success", "data": {"list": []}}


sf.post_json = fake_slow
started = time.time()
results = ka.probe_all()
elapsed = time.time() - started
check("4 个账号都探到", len(results) == 4, str(len(results)))
check("确实是并行的（<0.9s，串行要 1.2s）", elapsed < 0.9, f"{elapsed:.2f}s")
check("结果按账号排序", [r["account_id"] for r in results] == ["acc_1", "acc_2", "acc_3", "acc_4"],
      str([r["account_id"] for r in results]))
check("全部正常", all(r["alive"] is True for r in results))

# ------------------------------------------------------------- 5. 账号隔离
print("\n[5] 账号隔离（不串号）")


def fake_capture(path, body, base=None, timeout=60, raise_auth=True):
    cookie = sf.get_cookie_header()
    return {"code": 0, "msg": cookie, "data": {"list": []}}


sf.post_json = fake_capture
results = ka.probe_all()
by_id = {r["account_id"]: r for r in results}
check("acc_1 用自己的 Cookie", "token-1" in by_id["acc_1"]["msg"], by_id["acc_1"]["msg"])
check("acc_2 用自己的 Cookie", "token-2" in by_id["acc_2"]["msg"], by_id["acc_2"]["msg"])
check("acc_3 用自己的 Cookie", "token-3" in by_id["acc_3"]["msg"], by_id["acc_3"]["msg"])
check("acc_4 用自己的 Cookie", "token-4" in by_id["acc_4"]["msg"], by_id["acc_4"]["msg"])
check("没有任何账号拿到别人的 Cookie",
      all(f"token-{r['account_id'][-1]}" in r["msg"] for r in results))

# 只探指定账号
results = ka.probe_all(account_ids=["acc_2", "acc_4"])
check("可按 id 过滤", [r["account_id"] for r in results] == ["acc_2", "acc_4"],
      str([r["account_id"] for r in results]))

# ------------------------------------------------------------- 6. 一轮汇总
print("\n[6] 一轮巡检的汇总与写回")
write_store(make_accounts(4), active="acc_1")


def fake_mixed(path, body, base=None, timeout=60, raise_auth=True):
    # acc_1 正常、acc_2 过期、acc_3 无权限、acc_4 网络错
    token = sf.get_cookie_header()
    if "token-2" in token:
        return {"code": 2001, "msg": "验证失败", "data": None}
    if "token-3" in token:
        return {"code": 360000, "msg": "您没有店铺访问权限", "data": None}
    if "token-4" in token:
        raise RuntimeError("连接重置")
    return {"code": 0, "msg": "success", "data": {"list": []}}


sf.post_json = fake_mixed
summary = ka.run_once()
check("总数 4", summary["total"] == 4, str(summary["total"]))
check("正常 2（acc_1 + 无权限的 acc_3）", summary["alive"] == 2, str(summary["alive"]))
check("过期 1", summary["expired"] == 1, str(summary["expired"]))
check("未判定 1", summary["unknown"] == 1, str(summary["unknown"]))
check("过期账号被点名", summary["expired_accounts"][0]["id"] == "acc_2",
      str(summary["expired_accounts"]))
check("耗时是毫秒数", isinstance(summary["elapsed_ms"], int), f"{summary['elapsed_ms']}ms")

store = read_store()
acc1 = next(a for a in store["accounts"] if a["id"] == "acc_1")
acc2 = next(a for a in store["accounts"] if a["id"] == "acc_2")
check("结果写回了账号池", bool(acc1.get("keepalive")), str(acc1.get("keepalive")))
check("acc_1 记为正常", acc1["keepalive"]["alive"] is True, str(acc1["keepalive"]["alive"]))
check("acc_2 记为过期", acc2["keepalive"]["alive"] is False, str(acc2["keepalive"]["alive"]))
check("写了 last_at", bool(acc1["keepalive"].get("last_at")), acc1["keepalive"].get("last_at", ""))

# ------------------------------------------------------------- 7. 连续次数
print("\n[7] 连续正常次数（ok_streak）")
write_store(make_accounts(1), active="acc_1")
sf.post_json = fake_post_json
for _ in range(3):
    ka.run_once()
ka_1 = read_store()["accounts"][0]["keepalive"]
check("连续 3 次正常 → streak=3", ka_1["ok_streak"] == 3, str(ka_1["ok_streak"]))
check("记录了首次正常时间", bool(ka_1.get("first_ok_at")), ka_1.get("first_ok_at", ""))

sf.post_json = fake_auth_fail
ka.run_once()
ka_1 = read_store()["accounts"][0]["keepalive"]
check("失效后 streak 归零", ka_1["ok_streak"] == 0, str(ka_1["ok_streak"]))
check("失效时 alive=False", ka_1["alive"] is False, str(ka_1["alive"]))

sf.post_json = fake_post_json
ka.run_once()
ka_1 = read_store()["accounts"][0]["keepalive"]
check("恢复后重新计数", ka_1["ok_streak"] == 1, str(ka_1["ok_streak"]))

# ------------------------------------------------------------- 8. 历史上限
print("\n[8] 历史记录上限")
write_store(make_accounts(1), active="acc_1")
sf.post_json = fake_post_json
for _ in range(70):
    ka.run_once()
ka_1 = read_store()["accounts"][0]["keepalive"]
check("历史只留 60 条", len(ka_1["history"]) == 60, str(len(ka_1["history"])))
check("留下的是最近的（末条 alive=True）", ka_1["history"][-1]["alive"] is True,
      str(ka_1["history"][-1]))
check("streak 累加到 70", ka_1["ok_streak"] == 70, str(ka_1["ok_streak"]))

# ------------------------------------------------------------- 9. 存活时长
print("\n[9] 「连续正常多久」换算")
import datetime as _dt
write_store([{
    "id": "acc_1", "label": "账号1", "cookies": {"sf_u": "t"},
    "keepalive": {
        "alive": True, "last_at": "2026-12-11T10:00:00", "code": 0, "msg": "success",
        "latency_ms": 150, "ok_streak": 48,
        "first_ok_at": (_dt.datetime.now() - _dt.timedelta(hours=50)).isoformat(timespec="seconds"),
        "history": [],
    },
}], active="acc_1")
status = ka.status()
survival = status["accounts"][0]["survival"]
check("能算出连续正常小时数", survival["alive_hours"] >= 49.5, f"{survival['alive_hours']}h")
check("status 带出 streak", survival["ok_streak"] == 48, str(survival["ok_streak"]))
check("已过期账号数为 0", status["expired_count"] == 0, str(status["expired_count"]))
check("间隔暴露给前端", status["interval_minutes"] == ka.clamp_interval(None),
      str(status["interval_minutes"]))
check("上下限也暴露（前端做选项约束）",
      status["limits"]["min"] == 5 and status["limits"]["max"] == 1440,
      str(status["limits"]))

# 过期账号要能被 status 点出来
write_store([{
    "id": "acc_9", "label": "过期账号", "cookies": {"sf_u": "t"},
    "keepalive": {"alive": False, "last_at": "2026-12-11T10:00:00", "code": 2001,
                  "msg": "验证失败", "history": []},
}], active="acc_9")
status = ka.status()
check("过期账号计入 expired_count", status["expired_count"] == 1, str(status["expired_count"]))
check("过期账号带 label（横幅要用）", status["expired"][0]["label"] == "过期账号",
      str(status["expired"]))

# ------------------------------------------------------------ 10. 开关与配置
print("\n[10] 开关与间隔配置")
write_store(make_accounts(2), active="acc_1")
sf.post_json = fake_post_json

st = ka.stop()
check("停掉后 enabled=False", st["enabled"] is False, str(st["enabled"]))
check("停掉后 next_run 清空", st["next_run"] == "", repr(st["next_run"]))

st = ka.configure(enabled=False)
check("configure 也能停", st["enabled"] is False, str(st["enabled"]))

st = ka.configure(interval_minutes=3)
check("间隔被夹到 5", st["interval_minutes"] == 5, str(st["interval_minutes"]))

st = ka.configure(interval_minutes=120)
check("间隔改成 120", st["interval_minutes"] == 120, str(st["interval_minutes"]))

# 恢复原状，别把线程留在测试进程里
ka.stop()
sf.post_json = _orig_post_json

# ---------------------------------------------------------------- 收尾
print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(0 if FAIL == 0 else 1)
