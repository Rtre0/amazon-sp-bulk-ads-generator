# -*- coding: utf-8 -*-
"""v2.29 验收测试：运行日志、操作审计与接口请求统计（后端）。

覆盖：
  1. 运行日志文件：按天写入、级别/关键词过滤、异常堆栈、旧文件清理、文件名校验
  2. 操作审计表：写入 / 条件查询 / 清理 / 动作名映射
  3. HTTP 记录：写操作落审计、读操作不落、慢请求与 5xx 写文件、图片代理跳过
  4. ERP 请求统计：并发峰值、近 1/5 分钟计数、登录失效事件与失效前请求量留证
  5. 客户端埋点：post_json / post_form 记录账号、接口、耗时、code；不泄露 Cookie 值
  6. 账号/Cookie 变更审计 + 巡检失效/恢复审计

运行：venv/Scripts/python.exe tests/test_25_app_log.py
"""
import io
import json
import os
import sys
import tempfile
import time
import urllib.error

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")
os.environ["SELLFOX_HOME"] = tempfile.mkdtemp(prefix="applog_test_")

import core.app_log as al  # noqa: E402
import core.database as db  # noqa: E402
import core.sellfox_client as sf  # noqa: E402
import core.cookie_keepalive as ka  # noqa: E402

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
print("v2.29 验收：运行日志与操作审计（后端）")
print("=" * 78)

db.init_db()
al.ensure_schema()

# ---------------------------------------------------------------- 1. 文件日志
print("\n[1] 运行日志文件")
al.write_line("INFO", "test", "第一条测试日志 hello")
al.write_line("WARNING", "test", "第二条警告 warn-keyword")
al.write_line("ERROR", "test", "第三条错误 line1\nline2")
files = al.list_log_files()
check("生成当天日志文件", len(files) >= 1 and files[0]["name"].startswith("app-"), str(files[:1]))
today_file = files[0]["name"]
check("文件列表带大小（KB）", "size_kb" in files[0] and files[0]["size_kb"] >= 0)
tail = al.tail_log(today_file, lines=100)
check("能读回刚写入的日志", tail["ok"] and any("第一条测试日志" in x for x in tail["lines"]))
check("换行被压成单行（不破坏日志结构）", any("line1 | line2" in x for x in tail["lines"]))
only_err = al.tail_log(today_file, lines=100, level="ERROR")
check("按级别过滤", only_err["ok"] and all("[ERROR]" in x for x in only_err["lines"])
      and any("第三条错误" in x for x in only_err["lines"]))
kw = al.tail_log(today_file, lines=100, keyword="warn-keyword")
check("按关键词过滤", len(kw["lines"]) == 1 and "第二条警告" in kw["lines"][0])
bad = al.tail_log("../secret.log", lines=10)
check("拒绝目录穿越文件名", bad["ok"] is False and not bad["lines"])
bad2 = al.tail_log("app-2020-01-01.log", lines=10)
check("不存在的文件返回失败", bad2["ok"] is False)
check("download 路径校验同样拒绝非法名", al.log_file_path("../x") == "" and al.log_file_path("a.log") == "")

old_p = os.path.join(al.LOG_DIR, "app-2020-01-01.log")
with open(old_p, "w", encoding="utf-8") as f:
    f.write("old log\n")
old_time = time.time() - 30 * 86400
os.utime(old_p, (old_time, old_time))
al.cleanup_old_logs(force=True)
check("清理超过保留天数的旧日志", not os.path.exists(old_p))

try:
    raise ValueError("模拟异常 boom")
except ValueError as exc:
    al.log_exception("test", "捕获异常", exc)
tail2 = al.tail_log(today_file, lines=200)
check("异常堆栈写入日志", any("ValueError" in x and "模拟异常" in x for x in tail2["lines"]))

# ---------------------------------------------------------------- 2. 操作审计
print("\n[2] 操作审计表")
ok = al.audit(
    "创建类目广告", shop_id="100001", account_id="acc_demo",
    target="ff061/手动ロースター", result="ok", message="成功 2 条",
    detail={"success": 2, "failed": 0}, batch_id="b1", elapsed_ms=321, source="api",
)
check("写入审计成功", ok is True)
al.audit("创建类目广告", shop_id="100002", result="fail", message="同名活动冲突", elapsed_ms=12)
rows = al.list_audits(limit=50)
check("能查到审计记录", len(rows) >= 2 and rows[0]["action"] == "创建类目广告")
r0 = next(r for r in rows if r["batch_id"] == "b1")
check("字段完整（店铺/账号/对象/耗时/来源）",
      r0["shop_id"] == "100001" and r0["account_id"] == "acc_demo"
      and r0["target"].startswith("ff061") and r0["elapsed_ms"] == 321 and r0["source"] == "api",
      str({k: r0[k] for k in ("shop_id", "account_id", "elapsed_ms", "source")}))
check("detail 可解析为 JSON", (r0.get("detail_obj") or {}).get("success") == 2)
check("按店铺筛选", len(al.list_audits(shop_id="100002")) >= 1
      and all(x["shop_id"] == "100002" for x in al.list_audits(shop_id="100002")))
check("按结果筛选", all(x["result"] == "fail" for x in al.list_audits(result="fail")))
check("按关键词搜索", any(x["message"].find("同名活动冲突") >= 0 for x in al.list_audits(keyword="同名活动")))
check("按日期筛选（今天）", len(al.list_audits(start=time.strftime("%Y-%m-%d"))) >= 2)
check("按动作名模糊筛选", len(al.list_audits(action="类目")) >= 2)

old_row_id = 999999
conn = db.get_conn()
conn.execute(
    "INSERT INTO operation_log (created_at, action, result) VALUES (?,?,?)",
    ("2020-01-01 00:00:00", "过期记录", "ok"),
)
conn.commit()
deleted = al.cleanup_audits(force=True)
check("清理超过 90 天的审计", deleted >= 1 and not any(x["action"] == "过期记录" for x in al.list_audits(limit=500)))

check("动作名映射：已知接口", al.action_label("/api/category-ads/create") == "创建类目广告")
check("动作名映射：未知接口原样", al.action_label("/api/unknown/x") == "/api/unknown/x")
check("动作名映射：店铺别名接口", al.action_label("/api/shops/123/alias") == "修改店铺备注")

# ---------------------------------------------------------------- 3. HTTP 记录
print("\n[3] HTTP 中间件记录（record_http）")
before = len(al.list_audits(limit=500))
al.record_http("GET", "/api/shops", 200, 50)
check("GET 请求不写审计", len(al.list_audits(limit=500)) == before)
al.record_http("POST", "/api/category-ads/create", 200, 88, "shop_id=100001")
rows_after = al.list_audits(limit=50)
check("POST 写操作落审计", len(rows_after) == before + 1 and rows_after[0]["action"] == "创建类目广告",
      rows_after[0]["action"])
check("审计带耗时与结果", rows_after[0]["elapsed_ms"] == 88 and rows_after[0]["result"] == "ok")
check("查询串里的 shop_id 被带入", rows_after[0]["shop_id"] == "100001")
al.record_http("POST", "/api/category-ads/create", 422, 5)
check("4xx 记为失败", al.list_audits(limit=1)[0]["result"] == "fail")
al.record_http("POST", "/api/image-proxy", 200, 10)
al.record_http("POST", "/api/logs/audit", 200, 1)
check("图片代理与日志接口自身不写审计", len(al.list_audits(limit=500)) == before + 2)
al.record_http("GET", "/api/slow", 200, al.SLOW_REQUEST_MS + 10)
tline = al.tail_log(today_file, lines=50, keyword="慢请求")
check("慢请求写入文件日志", len(tline["lines"]) >= 1 and "/api/slow" in tline["lines"][-1])
al.record_http("POST", "/api/boom", 500, 30)
check("5xx 写错误日志", any("接口错误" in x for x in al.tail_log(today_file, lines=30)["lines"]))

# ---------------------------------------------------------------- 4. ERP 请求统计
print("\n[4] ERP 接口请求统计")
al.reset_erp_stats()
i1 = al.erp_begin()
i2 = al.erp_begin()
check("并发计数递增", i1 == 1 and i2 == 2)
al.erp_end("product/pageList", account_id="acc_a", code=0, ok=True, latency_ms=120, inflight=i1)
st = al.erp_stats(minutes=5, limit=10)
check("在途并发随结束递减", st["current_inflight"] == 1)
check("并发峰值被记录", st["peak_inflight"] == 2, str(st["peak_inflight"]))
check("今日/近 1 分钟计数", st["today_total"] == 1 and st["last_1m"] == 1)
check("按分钟统计含当前分钟", any(m["count"] == 1 for m in st["per_minute"]))
check("最近调用带账号/接口/耗时",
      st["recent_calls"][0]["endpoint"] == "product/pageList"
      and st["recent_calls"][0]["account_id"] == "acc_a"
      and st["recent_calls"][0]["latency_ms"] == 120)

al.erp_end("commonMultiShop/getCampaignList", account_id="acc_b", code=2001,
           ok=False, auth_fail=True, latency_ms=88, error="验证失败", inflight=i2)
st = al.erp_stats(minutes=5, limit=10)
check("登录失效计入 auth_fail_total", st["auth_fail_total"] == 1)
ev = st["recent_auth_events"][0]
check("失效事件带返回码与账号", ev["code"] == 2001 and ev["account_id"] == "acc_b")
check("失效事件记录失效前请求量与并发峰值", ev["last_60s"] >= 2 and ev["peak_inflight"] >= 2,
      json.dumps({k: ev[k] for k in ("last_10s", "last_60s", "peak_inflight")}))
check("登录失效写 ERROR 日志", any("登录态失效" in x and "code=2001" in x
                                for x in al.tail_log(today_file, lines=50, level="ERROR")["lines"]))
check("登录失效自动写审计（含速率证据）",
      any(x["action"] == "登录态失效" and (x.get("detail_obj") or {}).get("peak_inflight", 0) >= 2
          for x in al.list_audits(limit=20)))
audit_cnt = len([x for x in al.list_audits(limit=100) if x["action"] == "登录态失效"])
al.erp_end("x/y", account_id="acc_b", code=2001, ok=False, auth_fail=True, error="验证失败")
check("同账号 60 秒内不重复刷审计",
      len([x for x in al.list_audits(limit=100) if x["action"] == "登录态失效"]) == audit_cnt)
al.erp_end("x/y", account_id="acc_c", code=2001, ok=False, auth_fail=True, error="验证失败")
check("不同账号失效单独记审计",
      len([x for x in al.list_audits(limit=100) if x["action"] == "登录态失效"]) == audit_cnt + 1)
check("recent_erp_calls 新的在前",
      al.recent_erp_calls(5)[0]["endpoint"] == "x/y")
al.reset_erp_stats()
check("统计可重置", al.erp_stats()["today_total"] == 0)

# ---------------------------------------------------------------- 5. 客户端埋点
print("\n[5] ERP 客户端埋点（post_json / post_form）")
SECRET = "super-secret-cookie-value-12345"


class FakeResp:
    def __init__(self, payload, status=200):
        self.status = status
        self._b = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


orig_urlopen = sf.urllib.request.urlopen
try:
    acc = sf.upsert_account_cookies({"sf_u": SECRET, "sf_help": "1"}, label="埋点测试号")
    aid = acc.get("id")
    check("创建账号成功", bool(aid))
    rows_cookie = al.list_audits(action="更新账号登录态", limit=20)
    check("账号 Cookie 更新写审计", len(rows_cookie) >= 1 and rows_cookie[0]["account_id"] == aid)
    check("审计与日志都不包含 Cookie 明文",
          all(SECRET not in json.dumps(x, ensure_ascii=False) for x in rows_cookie)
          and SECRET not in "\n".join(al.tail_log(today_file, lines=500)["lines"]))

    sf.urllib.request.urlopen = lambda req, timeout=60: FakeResp({"code": 0, "msg": "success", "data": {"ok": 1}})
    with sf.use_account(aid):
        res = sf.post_json("test/demo", {"k": 1})
    check("post_json 正常返回", res.get("code") == 0)
    calls = al.recent_erp_calls(10)
    check("post_json 记录调用（接口/账号/正常）",
          calls[0]["endpoint"] == "test/demo" and calls[0]["account_id"] == aid and calls[0]["ok"] is True,
          json.dumps(calls[0], ensure_ascii=False))
    check("文件日志记录了接口调用", any("test/demo" in x and "account=" + aid in x
                                  for x in al.tail_log(today_file, lines=100)["lines"]))

    sf.urllib.request.urlopen = lambda req, timeout=60: FakeResp({"code": 2001, "msg": "验证失败"})
    raised = False
    with sf.use_account(aid):
        try:
            sf.post_json("test/auth-fail", {})
        except RuntimeError as exc:
            raised = "登录已失效" in str(exc)
    check("post_json 登录失效抛错", raised)
    calls = al.recent_erp_calls(10)
    check("登录失效记录 auth_fail + code",
          calls[0]["auth_fail"] is True and calls[0]["code"] == 2001 and calls[0]["ok"] is False,
          json.dumps(calls[0], ensure_ascii=False))
    check("客户端登录失效写入事件表",
          al.erp_stats()["auth_fail_total"] >= 1 and any(x["endpoint"] == "test/auth-fail"
                                                          for x in al.erp_stats()["recent_auth_events"]))

    sf.urllib.request.urlopen = lambda req, timeout=60: FakeResp(
        {"code": 0, "data": "{\"rows\":[1,2]}"})
    res2 = sf.post_form("product/pageList", {"pageNo": 1})
    check("post_form 二次反序列化仍正常", isinstance(res2.get("data"), dict) and res2["data"].get("rows") == [1, 2])
    check("post_form 也被记录", al.recent_erp_calls(1)[0]["endpoint"].endswith("product/pageList"))

    def _raise_http(req, timeout=60):
        raise urllib.error.HTTPError("http://x", 401, "Unauthorized", {}, io.BytesIO(b"no"))
    sf.urllib.request.urlopen = _raise_http
    failed = False
    with sf.use_account(aid):
        try:
            sf.post_json("test/http-401", {})
        except RuntimeError:
            failed = True
    check("HTTP 401 抛错并记录", failed and al.recent_erp_calls(1)[0]["auth_fail"] is True
          and al.recent_erp_calls(1)[0]["ok"] is False)
finally:
    sf.urllib.request.urlopen = orig_urlopen

# ---------------------------------------------------------------- 6. 巡检审计
print("\n[6] 巡检失效 / 恢复审计")
acc2 = sf.upsert_account_cookies({"sf_u": "second-secret", "sf_help": "1"}, label="巡检测试号")
aid2 = acc2.get("id")
orig_probe = ka.probe_all
try:
    ka.probe_all = lambda ids=None, timeout=15: [{
        "account_id": aid2, "label": "巡检测试号", "alive": False,
        "code": 2001, "msg": "验证失败", "latency_ms": 90,
    }]
    r = ka.run_once()
    check("巡检结果仍返回原有结构", r["ok"] is True and r["expired"] == 1 and r["total"] == 1)
    check("巡检发现失效写审计", any(x["action"] == "巡检发现登录态失效" and x["account_id"] == aid2
                                for x in al.list_audits(limit=20)))
    check("巡检写运行日志", any("巡检一轮" in x for x in al.tail_log(today_file, lines=100)["lines"]))

    ka.probe_all = lambda ids=None, timeout=15: [{
        "account_id": aid2, "label": "巡检测试号", "alive": True,
        "code": 0, "msg": "success", "latency_ms": 80,
    }]
    r2 = ka.run_once()
    check("巡检恢复正常", r2["alive"] == 1 and r2["expired"] == 0)
    check("恢复写审计", any(x["action"] == "登录态已恢复" and x["account_id"] == aid2
                         for x in al.list_audits(limit=20)))
    # 再探一次正常：不应重复写恢复审计
    ka.run_once()
    cnt_rec = len([x for x in al.list_audits(limit=50) if x["action"] == "登录态已恢复"])
    check("持续正常不重复刷恢复审计", cnt_rec == 1, str(cnt_rec))
finally:
    ka.probe_all = orig_probe

print("=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(1 if FAIL else 0)
