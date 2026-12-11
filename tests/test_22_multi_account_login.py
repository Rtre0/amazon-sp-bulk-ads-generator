# -*- coding: utf-8 -*-
"""v2.27.1 验收测试：多账号依次登录（每个账号独立浏览器 profile）。

背景：以前所有账号共用一个浏览器 profile，登完 A 再登 B 时浏览器里还留着
A 的登录态，代码「检测到已登录」直接抓回 A 的 Cookie —— 用户看到的就是
「一次只能登一个账号」。这组用例锁住修复后的行为。

只测纯逻辑，不启动浏览器：
  1. 账号名指纹稳定（大小写 / 空格不敏感），且不落明文手机号
  2. 不同账号 → 不同 profile 目录；同一账号 → 同一目录
  3. 按账号名匹配已有账号（Cookie 变了也不会重复建）
  4. 不同账号建不同记录
  5. 没传账号名时回退到 Cookie 指纹
  6. 备注名更新不影响账号归属
"""
import json
import os
import sys
import tempfile
from pathlib import Path

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

from core import sellfox_client as sf  # noqa: E402

OK = FAIL = 0


def check(name, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [PASS] {name} {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


# 隔离：账号池指向临时文件，绝不碰真实 config/sf_cookies.json
TMP = Path(tempfile.mkdtemp(prefix="ma_test_"))
sf.COOKIE_FILE = str(TMP / "sf_cookies.json")


def write_store(accounts, active=""):
    store = {"_version": 2, "active": active, "accounts": accounts}
    Path(sf.COOKIE_FILE).write_text(
        json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")


def read_store():
    return json.loads(Path(sf.COOKIE_FILE).read_text(encoding="utf-8"))


print("=" * 78)
print("v2.27.1 验收：多账号依次登录（独立 profile）")
print("=" * 78)

# ------------------------------------------------------------ 1. 账号名指纹
print("\n[1] 账号名指纹")
k1 = sf._user_key("13800001111")
check("有值且定长 12", len(k1) == 12, k1)
check("同输入同结果", sf._user_key("13800001111") == k1)
check("大小写不敏感", sf._user_key("Abc@X.com") == sf._user_key("abc@x.com"))
check("首尾空格不敏感", sf._user_key("  13800001111  ") == k1)
check("不同账号不同指纹", sf._user_key("13800001111") != sf._user_key("13800002222"))
check("空账号返回空串", sf._user_key("") == "" and sf._user_key("   ") == "")
check("不落明文手机号", "13800001111" not in k1, k1)

# ------------------------------------------------------------ 2. profile 目录
print("\n[2] 每个账号一个浏览器 profile 目录")
d1 = sf.login_profile_dir("13800001111")
d2 = sf.login_profile_dir("13800002222")
check("不同账号 → 不同目录", d1 != d2, f"{d1} vs {d2}")
check("同一账号 → 同一目录", sf.login_profile_dir("13800001111") == d1)
check("目录挂在 LOGIN_PROFILE_DIR 下",
      os.path.dirname(d1) == os.path.normpath(sf.LOGIN_PROFILE_DIR), d1)
check("目录名带账号指纹", os.path.basename(d1) == f"u_{k1}", os.path.basename(d1))
check("空账号退回默认目录", sf.login_profile_dir("") == sf.LOGIN_PROFILE_DIR,
      sf.login_profile_dir(""))

# ------------------------------------------------------------ 3. 按账号名更新
print("\n[3] 同一个账号重新登录 → 更新，不重复建")
write_store([], active="")
a1 = sf.upsert_account_cookies(
    {"sf_u": "token-old", "JSESSIONID": "j1"}, label="账号A",
    username="13800001111")
store = read_store()
check("第一次登录建了 1 条", len(store["accounts"]) == 1, str(len(store["accounts"])))
check("记下了账号指纹", store["accounts"][0].get("user_key") == k1,
      str(store["accounts"][0].get("user_key")))
check("没存明文手机号", "13800001111" not in json.dumps(store, ensure_ascii=False))

# 同一个账号重新登录：Cookie 变了（sf_u 换新），仍应更新同一条
a2 = sf.upsert_account_cookies(
    {"sf_u": "token-new"}, label="账号A", username="13800001111")
store = read_store()
check("重新登录还是 1 条（没重复建）", len(store["accounts"]) == 1,
      str(len(store["accounts"])))
check("id 保持不变", a1["id"] == a2["id"], f"{a1['id']} -> {a2['id']}")
check("Cookie 已更新为新值",
      store["accounts"][0]["cookies"].get("sf_u") == "token-new",
      str(store["accounts"][0]["cookies"].get("sf_u")))
check("旧的 JSESSIONID 被合并保留",
      store["accounts"][0]["cookies"].get("JSESSIONID") == "j1",
      str(store["accounts"][0]["cookies"].get("JSESSIONID")))

# ------------------------------------------------------------ 4. 不同账号分开
print("\n[4] 不同账号 → 不同记录")
a3 = sf.upsert_account_cookies(
    {"sf_u": "token-b"}, label="账号B", username="13800002222")
store = read_store()
check("现在有 2 条", len(store["accounts"]) == 2, str(len(store["accounts"])))
check("B 的 id 和 A 不同", a3["id"] != a1["id"], f"{a3['id']} vs {a1['id']}")
check("两条各自带自己的指纹",
      {acc.get("user_key") for acc in store["accounts"]} == {k1, sf._user_key("13800002222")},
      str([acc.get("user_key") for acc in store["accounts"]]))

# 再登一个 C
sf.upsert_account_cookies({"sf_u": "token-c"}, label="账号C", username="13800003333")
check("三条并存", len(read_store()["accounts"]) == 3, str(len(read_store()["accounts"])))

# ------------------------------------------------------------ 5. 无账号名回退
print("\n[5] 没传账号名时回退到 Cookie 指纹")
write_store([], active="")
p1 = sf.upsert_account_cookies({"sf_u": "same-token"}, label="粘贴进来的")
p2 = sf.upsert_account_cookies({"sf_u": "same-token"}, label="又粘一次")
store = read_store()
check("相同 Cookie 不重复建", len(store["accounts"]) == 1, str(len(store["accounts"])))
check("id 一致", p1["id"] == p2["id"], f"{p1['id']} vs {p2['id']}")
check("没有 user_key 字段或为空", not store["accounts"][0].get("user_key"),
      str(store["accounts"][0].get("user_key")))

# ------------------------------------------------------------ 6. 备注名更新
print("\n[6] 改备注名不影响账号归属")
write_store([], active="")
sf.upsert_account_cookies({"sf_u": "t1"}, label="旧备注", username="13800001111")
sf.upsert_account_cookies({"sf_u": "t1b"}, label="新备注", username="13800001111")
store = read_store()
check("仍只有 1 条", len(store["accounts"]) == 1, str(len(store["accounts"])))
check("备注已更新", store["accounts"][0]["label"] == "新备注",
      store["accounts"][0]["label"])
check("指纹没变", store["accounts"][0].get("user_key") == k1,
      str(store["accounts"][0].get("user_key")))

# ------------------------------------------------------------ 7. 空 Cookie
print("\n[7] 空 Cookie 不写库")
write_store([], active="")
r = sf.upsert_account_cookies({}, label="空", username="13800001111")
check("返回空 dict", r == {}, str(r))
check("账号池仍为空", len(read_store()["accounts"]) == 0,
      str(len(read_store()["accounts"])))

# ---------------------------------------------------------------- 收尾
print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(0 if FAIL == 0 else 1)
