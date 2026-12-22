"""赛狐 ERP API 客户端。

严格遵循 ``ads_data_fetch_guide.md`` 第 0 节规范实现：
- Cookie 管理：读取本地 ``config/sf_cookies.json`` + Playwright CDP 自动抓取 + 手动粘贴
- 双协议请求：``post_json`` 用于 CPC 网关广告接口，``post_form`` 用于商品接口
- 自动反序列化嵌套 ``data`` 字符串
- 二次过滤校验（接口过滤参数不严格生效）

接口清单
---------
**取数（ads_data_fetch_guide.md）**
- ``fetch_product_page`` — 在线商品分页拉取（form 编码，BASE 参数）
- ``fetch_all_campaigns`` — 活动列表（含全量指标）
- ``fetch_ad_products`` — 广告产品列表（campaignId → SKU/ASIN 映射）
- ``fetch_search_terms`` — 搜索词数据；同一接口 ``multiple/search/getAllSearchData``
  通过 ``searchQueryType`` 切换两个维度：
  ``searchKeyword``（用户搜索词）/ ``searchAsin``（投放产生 ASIN）。
  ⚠️ pageSize 上限 500，且服务端按 impressions 排序不稳定，翻页会随机漏行；
  调用方应**按店铺分片**（单店单日 < 500 行，不翻页），见 sync_service。
- ``fetch_suggested_bid`` — 投放建议竞价

**创建（sellfox_sp_create_api.md）**
- ``create_sp_auto_ad`` — 创建自动投放 SP 广告
- ``create_sp_manual_ad`` — 创建手动关键词 SP 广告

**写操作（v2.25 / v2.26 实测）**
- ``set_campaign_state`` — 暂停 / 开启活动（``adCampaign/sp/updateState``）
- ``rename_campaign`` / ``rename_campaigns`` — 活动改名
  （``spCampaign/updateName``，form 编码，入参是赛狐内部 ``id``）
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime
import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
# 路径统一走 core.paths：设了 SELLFOX_HOME 就在项目外，否则仍在项目内
from core.paths import (  # noqa: E402
    BASE_DIR,
    CONFIG_DIR,
    COOKIE_FILE,
    CREDENTIALS_FILE,
    LOGIN_PROFILE_DIR,
)
from core import app_log  # noqa: E402

# 网关前缀
GW_CPC = "https://www.sellfox.com/api/gw/sellfox/sellfox-cpc/api/sellfox"
GW_PRODUCT = "https://www.sellfox.com/api/gw/sellfox/sellfox-product/sellfox/product"
ORIGIN = "https://www.sellfox.com"

# 日本站 marketplaceId
JP_MARKETPLACE_ID = "A1VC38T7YXB528"

# 默认 UA
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

# 商品列表接口的 BASE 参数（完整，缺一不可，见指南 3.1 节）
PRODUCT_BASE_PARAMS: Dict[str, str] = {
    "currency": "",
    "pageType": "child",
    "asinType": "asin",
    "shopIds": "",
    "marketplaceId": "",
    "labelIds": "",
    "labelQuery": "0",
    "onlineStatus": "active,inActive",
    "switchFulfillmentTo": "",
    "isVariation": "",
    "match": "",
    "lowCostStore": "",
    "searchField": "asin",
    "searchValue": "",
    "searchMode": "exact",
    "pageSize": "200",
    "pageNo": "1",
    "fullCid": "",
    "organiser": "",
    "startTime": "",
    "endTime": "",
    "buyBoxWinners": "",
    "defaultFilterType": "1",
    "productBundle": "",
    "useAdvanced": "1",
    "devIds": "",
    "advancedSearchItem": "",
    "defaultPageType": "1",
    "complianceStatus": "",
}


# ---------------------------------------------------------------------------
# Cookie 管理（多账号账号池）
# ---------------------------------------------------------------------------
# 一个赛狐账号只能看到自己权限内的店铺。实际业务中常有多套赛狐账号
# （例如 4 个账号分管不同店铺），Cookie 只存一份的话，每换一个账号就会
# 把上一个账号的登录态冲掉，同步必然串号。
#
# 存储结构（config/sf_cookies.json）::
#
#     {
#       "_version": 2,
#       "active": "acc_1a2b3c4d",
#       "accounts": [
#         {"id": "acc_1a2b3c4d", "label": "账号A",
#          "cookies": {"sf_u": "..."},
#          "shops": [{"shop_id": "100001", "shop_name": "店铺A-JP"}],
#          "created_at": "...", "updated_at": "...", "last_sync": "..."}
#       ]
#     }
#
# 兼容旧版：旧文件是扁平 ``{cookie名: 值}``，首次读取时自动包装成
# 「默认账号」，登录态不丢。
_STORE_LOCK = threading.RLock()

# 当前请求 / 当前同步任务使用哪个账号。None 表示用 active 账号。
# 用 ContextVar 而不是全局变量：同步时逐个账号切换，互不干扰。
_ACCOUNT_CTX: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "sf_account_id", default=None
)


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _new_account_id(cookies: Dict[str, str]) -> str:
    """按登录态指纹生成稳定 id，同一账号重复粘贴不会新增记录。"""
    seed = cookies.get("sf_u") or cookies.get("sf_uid") or ""
    if not seed:
        seed = "|".join(f"{k}={cookies[k]}" for k in sorted(cookies))
    return "acc_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]


def _user_key(username: str) -> str:
    """账号名的稳定指纹。只存 hash —— 赛狐账号是手机号，不落明文。"""
    raw = (username or "").strip().lower()
    if not raw:
        return ""
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def login_profile_dir(username: str) -> str:
    """每个赛狐账号一个独立的浏览器 profile 目录。

    以前所有账号共用 ``chrome-login-profile`` 一个目录，导致：登完 A 再登 B
    时，浏览器里还留着 A 的登录态，代码会「检测到已登录」直接抓 A 的 Cookie，
    用户看到的症状就是「一次只能登一个账号」。按账号名分目录之后，B 的
    profile 是空的，会正常走登录流程，A 的登录态也保留在它自己的目录里。
    """
    key = _user_key(username)
    if not key:
        return LOGIN_PROFILE_DIR
    return os.path.join(LOGIN_PROFILE_DIR, f"u_{key}")


def _empty_store() -> Dict[str, Any]:
    return {"_version": 2, "active": "", "accounts": []}


def _normalize_store(data: Any) -> Dict[str, Any]:
    """把任意历史格式归一成 v2 账号池结构。"""
    if isinstance(data, dict) and isinstance(data.get("accounts"), list):
        data.setdefault("_version", 2)
        data.setdefault("active", "")
        return data

    # 旧版：扁平 cookie 字典
    if isinstance(data, dict) and data:
        cookies = {
            k: v for k, v in data.items()
            if isinstance(k, str) and isinstance(v, str)
        }
        if cookies:
            aid = _new_account_id(cookies)
            return {
                "_version": 2,
                "active": aid,
                "accounts": [{
                    "id": aid,
                    "label": "默认账号",
                    "cookies": cookies,
                    "shops": [],
                    "created_at": _now_iso(),
                    "updated_at": _now_iso(),
                    "last_sync": "",
                }],
            }
    return _empty_store()


def _load_store() -> Dict[str, Any]:
    if not os.path.exists(COOKIE_FILE):
        return _empty_store()
    try:
        with open(COOKIE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, IOError):
        return _empty_store()

    store = _normalize_store(data)
    if store is not data:
        # 旧版扁平格式：顺手落盘成 v2，避免每次读取都重新迁移
        try:
            _save_store(store)
        except OSError:
            pass
    return store


def _save_store(store: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(COOKIE_FILE), exist_ok=True)
    tmp = COOKIE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    os.replace(tmp, COOKIE_FILE)   # 原子替换，避免写一半被读到


def _public_account(acc: Dict[str, Any], active_id: str = "") -> Dict[str, Any]:
    """给前端的账号信息（不含 Cookie 明文）。"""
    cookies = acc.get("cookies") or {}
    return {
        "id": acc.get("id", ""),
        "label": acc.get("label") or "未命名账号",
        "cookie_count": len(cookies),
        "has_login": "sf_u" in cookies,
        "valid": bool(cookies) and (
            "sf_u" in cookies or any("sf" in k for k in cookies)
        ),
        "shops": acc.get("shops") or [],
        "shop_count": len(acc.get("shops") or []),
        "active": acc.get("id") == active_id,
        "created_at": acc.get("created_at", ""),
        "updated_at": acc.get("updated_at", ""),
        "last_sync": acc.get("last_sync", ""),
        # 登录态巡检结果（v2.27）：alive 为 None 表示还没巡过 / 没判出来
        "keepalive": acc.get("keepalive") or {},
    }


def list_accounts() -> List[Dict[str, Any]]:
    """返回全部账号（不含 Cookie 明文），按创建时间排序。"""
    store = _load_store()
    active = store.get("active") or ""
    return [_public_account(a, active) for a in store["accounts"]]


def active_account_id() -> str:
    return _load_store().get("active") or ""


def get_account(account_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """取账号记录。

    ``account_id`` 为空时优先用 ContextVar（同步任务上下文），
    再退回 active 账号。显式指定了 id 但找不到时返回 ``None``——
    绝不能静默换成别的账号，否则就是串号。
    """
    explicit = account_id or _ACCOUNT_CTX.get()
    store = _load_store()
    accounts = store["accounts"]

    if explicit:
        for a in accounts:
            if a.get("id") == explicit:
                return a
        # 指定的账号不存在（被删了 / id 传错）：绝不回退到别的账号，
        # 否则就是拿 A 账号的登录态去拉 B 账号的数据。
        return None

    active = store.get("active")
    for a in accounts:
        if a.get("id") == active:
            return a
    return accounts[0] if accounts else None


@contextlib.contextmanager
def use_account(account_id: str):
    """临时切换当前线程/任务使用的账号，退出时自动还原。"""
    token = _ACCOUNT_CTX.set(account_id)
    try:
        yield
    finally:
        _ACCOUNT_CTX.reset(token)


def _current_account_id() -> str:
    """当前请求归属的账号 ID（上下文优先，其次当前激活账号）；只用于日志。"""
    aid = _ACCOUNT_CTX.get()
    if aid:
        return str(aid)
    try:
        return str(_load_store().get("active") or "")
    except Exception:  # noqa: BLE001
        return ""


def load_cookies() -> Dict[str, str]:
    """加载**当前上下文账号**的 Cookie。"""
    acc = get_account()
    if not acc:
        return {}
    return dict(acc.get("cookies") or {})


def save_cookies(cookies: Dict[str, str]) -> None:
    """把 Cookie 写回**当前上下文账号**；没有账号时自动建一个。"""
    with _STORE_LOCK:
        store = _load_store()
        aid = _ACCOUNT_CTX.get() or store.get("active")
        for a in store["accounts"]:
            if a.get("id") == aid:
                a["cookies"] = dict(cookies)
                a["updated_at"] = _now_iso()
                _save_store(store)
                return
        # 没有任何账号 → 用这份 Cookie 建默认账号
        new_id = _new_account_id(cookies)
        store["accounts"].append({
            "id": new_id,
            "label": "默认账号",
            "cookies": dict(cookies),
            "shops": [],
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "last_sync": "",
        })
        store["active"] = new_id
        _save_store(store)


def set_active_account(account_id: str) -> bool:
    with _STORE_LOCK:
        store = _load_store()
        if not any(a.get("id") == account_id for a in store["accounts"]):
            return False
        store["active"] = account_id
        _save_store(store)
    try:
        app_log.audit("切换当前账号", account_id=account_id, source="cookie")
    except Exception:  # noqa: BLE001
        pass
    return True


def update_account_shops(account_id: str, shops: List[Dict[str, str]]) -> None:
    """记录某账号能访问的店铺（用于前端分组展示与同步范围校验）。"""
    with _STORE_LOCK:
        store = _load_store()
        for a in store["accounts"]:
            if a.get("id") == account_id:
                a["shops"] = [
                    {"shop_id": str(s.get("shop_id", "")),
                     "shop_name": str(s.get("shop_name", ""))}
                    for s in shops if s.get("shop_id")
                ]
                a["updated_at"] = _now_iso()
                _save_store(store)
                return


def mark_account_sync(account_id: str) -> None:
    with _STORE_LOCK:
        store = _load_store()
        for a in store["accounts"]:
            if a.get("id") == account_id:
                a["last_sync"] = _now_iso()
                _save_store(store)
                return


def rename_account(account_id: str, label: str) -> bool:
    with _STORE_LOCK:
        store = _load_store()
        for a in store["accounts"]:
            if a.get("id") == account_id:
                a["label"] = (label or "").strip() or a.get("label") or "未命名账号"
                a["updated_at"] = _now_iso()
                _save_store(store)
                return True
        return False


def delete_account(account_id: str) -> bool:
    with _STORE_LOCK:
        store = _load_store()
        target = next((a for a in store["accounts"] if a.get("id") == account_id), None)
        before = len(store["accounts"])
        store["accounts"] = [
            a for a in store["accounts"] if a.get("id") != account_id
        ]
        if len(store["accounts"]) == before:
            return False
        if store.get("active") == account_id:
            store["active"] = (
                store["accounts"][0]["id"] if store["accounts"] else ""
            )
        _save_store(store)
    try:
        app_log.audit(
            "删除账号", account_id=account_id,
            target=(target or {}).get("label") or "", source="cookie",
        )
    except Exception:  # noqa: BLE001
        pass
    return True


def add_account(
    cookie_str: str,
    label: str = "",
    account_id: str = "",
    merge: bool = True,
) -> Dict[str, Any]:
    """新增或更新一个赛狐账号，返回账号信息（不含 Cookie 明文）。

    - 不传 ``account_id`` 时按登录态指纹判断：同一账号只会更新，不会重复新增。
    - ``merge=True`` 时与已有 Cookie 合并，避免只粘了部分 Cookie 把登录态冲掉。
    """
    parsed = parse_cookie_input(cookie_str)
    if not parsed:
        return {}
    return upsert_account_cookies(parsed, label=label, account_id=account_id, merge=merge)


def upsert_account_cookies(
    cookies: Dict[str, str],
    label: str = "",
    account_id: str = "",
    merge: bool = True,
    username: str = "",
) -> Dict[str, Any]:
    """把**已解析好的** ``{name: value}`` 写进账号池（新增或更新）。

    与 :func:`add_account` 的区别只是跳过文本解析，供「账号密码登录」直接落库。

    匹配顺序：指定 ``account_id`` → 账号名指纹 ``username`` → Cookie 指纹。
    带上 ``username`` 很关键：同一个赛狐账号重新登录后 ``sf_u`` 会变、Cookie
    指纹也就变了，只靠指纹会**重复建一个账号**；按账号名认人才能正确更新。
    """
    parsed = dict(cookies or {})
    if not parsed:
        return {}

    ukey = _user_key(username)

    with _STORE_LOCK:
        store = _load_store()
        target = None
        if account_id:
            target = next(
                (a for a in store["accounts"] if a.get("id") == account_id), None
            )
        if target is None and ukey:
            target = next(
                (a for a in store["accounts"] if a.get("user_key") == ukey), None
            )
        if target is None:
            fingerprint = _new_account_id(parsed)
            target = next(
                (a for a in store["accounts"] if a.get("id") == fingerprint), None
            )
        if target is None:
            target = {
                "id": _new_account_id(parsed),
                "label": (label or "").strip() or f"账号{len(store['accounts']) + 1}",
                "cookies": {},
                "shops": [],
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
                "last_sync": "",
                "user_key": ukey,
            }
            store["accounts"].append(target)
        else:
            if (label or "").strip():
                target["label"] = label.strip()
            if ukey:
                target["user_key"] = ukey

        merged = dict(target.get("cookies") or {}) if merge else {}
        merged.update(parsed)
        target["cookies"] = merged
        target["updated_at"] = _now_iso()

        if not store.get("active"):
            store["active"] = target["id"]
        _save_store(store)
        try:
            app_log.audit(
                "更新账号登录态", account_id=target["id"],
                target=target.get("label") or "",
                message=f"Cookie {len(merged)} 项",
                detail={"cookie_count": len(merged)},
                source="cookie",
            )
        except Exception:  # noqa: BLE001
            pass
        return _public_account(target, store.get("active") or "")


# Cookie 属性名（不是真正的 cookie，解析时要丢弃）
_COOKIE_ATTRS = {
    "path", "expires", "max-age", "domain", "secure", "httponly",
    "samesite", "priority", "partitioned", "version", "comment",
}
_KEY_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
# "Cookie: xxx" / "cookie: xxx"（Request Headers 里的行）
_HEADER_RE = re.compile(r"^\s*cookie\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
# cURL: -H 'Cookie: xxx' / --cookie 'xxx' / -b "xxx"
_CURL_H_RE = re.compile(
    r"-H\s+['\"](?:Cookie|cookie)\s*:\s*([^'\"]+)['\"]", re.MULTILINE
)
_CURL_B_RE = re.compile(
    r"(?:-b|--cookie)\s+['\"]([^'\"]+)['\"]", re.MULTILINE
)


def parse_cookie_input(text: str) -> Dict[str, str]:
    """把用户从浏览器粘贴的各种 Cookie 形态解析成 ``{name: value}``。

    支持：
    - 纯 Cookie 串 ``sf_u=xxx; sf_help=yyy``（DevTools 里「复制值」）
    - 带前缀 ``Cookie: sf_u=xxx; ...``
    - 整段 Request Headers（多行，自动挑出 cookie 行）
    - Chrome「Copy as cURL」整段（``-H 'Cookie: ...'`` / ``-b '...'``）
    - ``document.cookie`` 控制台输出
    - JSON 对象 ``{"sf_u": "xxx"}``
    - JSON 数组（EditThisCookie / Playwright 导出）``[{"name":"sf_u","value":"xxx"}]``

    只做解析，不落盘。
    """
    if not text or not text.strip():
        return {}
    raw = text.strip()

    # --- JSON ---
    if raw[0] in "{[":
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            data = None
        if isinstance(data, dict):
            # 可能是 Playwright 的 {"cookies": [...]} 包装
            if "cookies" in data and isinstance(data["cookies"], list):
                data = data["cookies"]
            else:
                return {
                    str(k).strip(): str(v).strip()
                    for k, v in data.items()
                    if _KEY_RE.match(str(k).strip()) and str(v).strip()
                }
        if isinstance(data, list):
            out: Dict[str, str] = {}
            for item in data:
                if not isinstance(item, dict):
                    continue
                k = str(item.get("name") or item.get("Name") or "").strip()
                v = str(item.get("value") or item.get("Value") or "").strip()
                if k and _KEY_RE.match(k):
                    out[k] = v
            return out

    # --- 从文本里抽出 cookie 值片段 ---
    chunks: List[str] = []
    chunks += [m.strip() for m in _CURL_H_RE.findall(raw)]
    chunks += [m.strip() for m in _CURL_B_RE.findall(raw)]
    chunks += [m.strip() for m in _HEADER_RE.findall(raw)]
    if not chunks:
        # 没有 "cookie:" 行 → 整段就是 cookie 串；顺手去掉可能有的一行前缀
        cleaned = re.sub(r"^\s*cookie\s*:\s*", "", raw, flags=re.IGNORECASE)
        chunks = [cleaned]

    cookies: Dict[str, str] = {}
    for chunk in chunks:
        chunk = chunk.strip().strip("'\"")
        for part in re.split(r"[;\n]", chunk):
            part = part.strip().strip("'\"")
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if not k or not _KEY_RE.match(k):
                continue
            if k.lower() in _COOKIE_ATTRS:
                continue
            # cURL 里 -b 可能带 URL / 路径，明显不是 cookie 的跳过
            if k.lower() in {"curl", "http", "https", "get", "post"}:
                continue
            cookies[k] = v
    return cookies


def update_cookies_from_dict(
    cookie_str: str,
    merge: bool = True,
    account_id: str = "",
    label: str = "",
) -> Dict[str, str]:
    """解析并保存前端粘贴的 Cookie，返回保存后的完整字典。

    ``merge=True``（默认）时与已有 Cookie 合并，只覆盖同名的键——
    避免用户只粘贴了部分 Cookie 就把整份登录态冲掉。

    ``account_id`` 为空时按登录态指纹自动归属：同一赛狐账号重复粘贴
    只会更新原账号，不会新增一条重复记录。
    """
    parsed = parse_cookie_input(cookie_str)
    if not parsed:
        return {}
    info = add_account(cookie_str, label=label, account_id=account_id, merge=merge)
    if not info:
        return {}
    with use_account(info["id"]):
        return load_cookies()


def grab_cookies_via_cdp(cdp_url: str = "http://127.0.0.1:9222") -> Dict[str, str]:
    """通过 Playwright CDP 连接本地 Chrome，自动抓取 sellfox.com 的 Cookie。

    前提：Chrome 带 ``--remote-debugging-port=9222`` 启动，且已登录赛狐。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError(
            "Playwright 未安装。请运行: pip install playwright && playwright install chromium"
        )

    with sync_playwright() as pw:
        try:
            browser = pw.chromium.connect_over_cdp(cdp_url)
        except Exception as exc:
            raise RuntimeError(
                f"无法连接 Chrome CDP ({cdp_url})。"
                f"请确保 Chrome 带 --remote-debugging-port=9222 启动。错误: {exc}"
            ) from exc

        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        cookies_list = ctx.cookies()
        sf_cookies = {
            c["name"]: c["value"]
            for c in cookies_list
            if "sellfox" in (c.get("domain") or "")
        }

    if not sf_cookies:
        raise RuntimeError(
            "Chrome 中未找到 sellfox.com 的 Cookie。请确保浏览器已登录赛狐后台。"
        )

    save_cookies(sf_cookies)
    return sf_cookies


def get_cookie_header() -> str:
    """返回 Cookie 请求头字符串。"""
    cookies = load_cookies()
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def has_valid_cookies() -> bool:
    """检查**本地是否存了** Cookie（至少包含 ``sf_u``）。

    ⚠️ 这不代表赛狐还认这份 Cookie。要判断「真能登录」请用
    :func:`probe_login`（会真打一次接口）。
    """
    cookies = load_cookies()
    return bool(cookies) and ("sf_u" in cookies or any("sf" in k for k in cookies))


# ---------------------------------------------------------------------------
# 登录态巡检（v2.27）
# ---------------------------------------------------------------------------
# 赛狐 Cookie 约 5 天过期，且服务端**不回传 Set-Cookie**（实测：响应头只有
# Date），所以「定期访问能否续期」只能靠长期观察。这里提供两个能力：
#   1. 一个 0.2 秒的轻量探测，用来高频巡检，不会拖慢别的事；
#   2. 把每次结果记下来，跑几天就能看出服务端到底是固定过期还是滑动过期。
_PROBE_PATH = "commonMultiShop/getCampaignList"


def probe_login(timeout: int = 15) -> Dict[str, Any]:
    """用**当前上下文账号**的 Cookie 打一次最轻的接口，判断登录态是否真活着。

    实测单次往返 0.13~0.19 秒（``pageSize=1`` 只取一行），适合每半小时巡检。

    返回::

        {"alive": True,  "code": 0,    "msg": "success",  "latency_ms": 187}
        {"alive": False, "code": 2001, "msg": "验证失败", "latency_ms": 203}
        {"alive": None,  "code": -1,   "msg": "...",      "latency_ms": 5000}

    ``alive=None`` 表示「没判出来」（网络异常、权限不足等），既不算活也不算死。
    """
    if not has_valid_cookies():
        return {"alive": None, "code": -1, "msg": "本地没有 Cookie", "latency_ms": 0}

    started = time.time()
    body = {"shopIdList": [], "type": "sp", "pageNo": 1, "pageSize": 1}
    try:
        resp = post_json(_PROBE_PATH, body, timeout=timeout, raise_auth=False)
    except Exception as exc:  # noqa: BLE001 —— 网络/HTTP 错误都算「没判出来」
        return {
            "alive": None,
            "code": -1,
            "msg": str(exc)[:200],
            "latency_ms": int((time.time() - started) * 1000),
        }

    code = resp.get("code")
    latency = int((time.time() - started) * 1000)
    if code in AUTH_ERROR_CODES:
        return {
            "alive": False,
            "code": code,
            "msg": str(resp.get("msg") or "验证失败"),
            "latency_ms": latency,
        }
    if code is None:
        # 网关回了 HTTP 200 但连 code 都没有，判断不了，别硬判成活或死
        return {
            "alive": None,
            "code": None,
            "msg": "返回里没有 code，无法判定",
            "latency_ms": latency,
        }
    # 其它业务码（如 360000 无店铺权限、360001 参数错）说明**鉴权是通的**，
    # 只是这个请求本身没成功 —— 不能判成登录过期。
    return {
        "alive": True,
        "code": code,
        "msg": str(resp.get("msg") or "success"),
        "latency_ms": latency,
    }


def update_account_keepalive(account_id: str, data: Dict[str, Any]) -> None:
    """把一次巡检结果写回账号（``keepalive`` 字段，历史只留最近 60 条）。"""
    with _STORE_LOCK:
        store = _load_store()
        for a in store["accounts"]:
            if a.get("id") == account_id:
                prev = a.get("keepalive") or {}
                history = list(prev.get("history") or [])
                history.append({
                    "at": data.get("at") or _now_iso(),
                    "alive": data.get("alive"),
                    "code": data.get("code"),
                })
                a["keepalive"] = {
                    "last_at": data.get("at") or _now_iso(),
                    "alive": data.get("alive"),
                    "code": data.get("code"),
                    "msg": data.get("msg") or "",
                    "latency_ms": data.get("latency_ms") or 0,
                    # 连续成功次数是「服务端是否滑动过期」最直接的证据：
                    # 若一直涨到超过 5 天，说明定期访问确实能续命。
                    "ok_streak": (prev.get("ok_streak") or 0) + 1 if data.get("alive") else 0,
                    "first_ok_at": (
                        prev.get("first_ok_at")
                        or (data.get("at") if data.get("alive") else "")
                    ),
                    "history": history[-60:],
                }
                _save_store(store)
                return


# ---------------------------------------------------------------------------
# 半自动登录：账号密码 + 人工输入图形验证码
# ---------------------------------------------------------------------------
# 赛狐登录页（密码登录）强制图形验证码，纯接口登录走不通。
# 这里用 Playwright 打开真实浏览器：自动填账号密码，验证码由用户肉眼输入，
# 登录成功后自动把 Cookie 抓下来写进账号池 —— 省掉「F12 找 cookie 再复制」。
LOGIN_URL = "https://www.sellfox.com/amzup-web-main/login.html"


def _load_credentials() -> Dict[str, Any]:
    if not os.path.exists(CREDENTIALS_FILE):
        return {}
    try:
        with open(CREDENTIALS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, IOError):
        return {}


def _save_credentials(data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(CREDENTIALS_FILE), exist_ok=True)
    tmp = CREDENTIALS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CREDENTIALS_FILE)


def remember_credentials(username: str, password: str, label: str = "") -> None:
    """记住账号密码（存在 SELLFOX_HOME/config，不进 Git）。"""
    username = (username or "").strip()
    if not username:
        return
    data = _load_credentials()
    data[username] = {
        "password": password or "",
        "label": label or "",
        "updated_at": _now_iso(),
    }
    _save_credentials(data)


def list_saved_credentials() -> List[Dict[str, Any]]:
    """已记住的账号列表（**不返回密码**）。"""
    return [
        {
            "username": u,
            "label": (v or {}).get("label", ""),
            "has_password": bool((v or {}).get("password")),
        }
        for u, v in _load_credentials().items()
    ]


def get_saved_password(username: str) -> str:
    entry = _load_credentials().get((username or "").strip()) or {}
    return str(entry.get("password") or "")


def _sf_cookie_dict(cookie_list: List[Dict[str, Any]]) -> Dict[str, str]:
    """从 Playwright 的 cookie 列表里挑出 sellfox.com 的键值对。"""
    out: Dict[str, str] = {}
    for c in cookie_list or []:
        domain = str(c.get("domain") or "")
        if "sellfox.com" not in domain:
            continue
        name = str(c.get("name") or "").strip()
        value = c.get("value")
        if name and value is not None:
            out[name] = str(value)
    return out


def login_and_capture(
    username: str,
    password: str = "",
    label: str = "",
    account_id: str = "",
    timeout: int = 300,
    on_stage: Optional[Callable[[str, str], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    force_login: bool = False,
) -> Dict[str, Any]:
    """打开浏览器完成赛狐登录，成功后自动抓 Cookie 写进账号池。

    流程：打开登录页 → 自动填账号密码 → **用户输入图形验证码并点登录** →
    轮询到 ``sf_u`` 即视为登录成功 → 抓 cookie → 写入账号池。

    **每个账号用独立的浏览器 profile**（见 :func:`login_profile_dir`），
    所以可以依次登录多个账号：登完 A 再登 B 时，B 的 profile 是空的，
    会正常走登录流程，不会像以前那样「检测到已登录」直接抓回 A 的 Cookie。

    Args:
        username / password: 赛狐账号密码。``password`` 为空时尝试用已记住的。
        label: 账号备注名（如「账号B（备用账号）」）。
        account_id: 指定要更新的账号；为空则先按账号名、再按 Cookie 指纹匹配。
        timeout: 等待登录的秒数（默认 300，够慢慢输验证码）。
        on_stage: 进度回调 ``(stage, message)``。
        should_cancel: 返回 True 时中止。
        force_login: 强制重新登录 —— 先清掉该 profile 里的旧 Cookie 再登录。
            同一个账号 Cookie 过期后重登时用，否则会被旧登录态挡住。

    Returns:
        ``{"ok": True, "account": {...}}`` 或 ``{"ok": False, "error": "..."}``
    """

    def _stage(s: str, m: str) -> None:
        if on_stage:
            try:
                on_stage(s, m)
            except Exception:  # noqa: BLE001 - 回调失败不影响登录
                pass

    username = (username or "").strip()
    if not username:
        return {"ok": False, "error": "请填写赛狐账号（手机号/用户名）"}
    if not password:
        password = get_saved_password(username)
    if not password:
        return {"ok": False, "error": "请填写密码（或先勾选「记住密码」登录一次）"}

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {
            "ok": False,
            "error": "Playwright 未安装：venv\\Scripts\\pip install playwright",
        }

    os.makedirs(LOGIN_PROFILE_DIR, exist_ok=True)
    profile_dir = login_profile_dir(username)
    os.makedirs(profile_dir, exist_ok=True)
    cookies: Dict[str, str] = {}

    _stage("opening", "正在打开赛狐登录页…")
    try:
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                profile_dir,
                channel="chrome",
                headless=False,
                args=["--no-first-run", "--no-default-browser-check"],
                viewport={"width": 1280, "height": 900},
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                if force_login:
                    # 同一个账号重新登录时，profile 里还留着已失效的旧 Cookie，
                    # 不清掉会「检测到已登录」直接抓旧的，等于白跑一趟。
                    try:
                        ctx.clear_cookies()
                    except Exception:  # noqa: BLE001
                        pass
                page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(1500)

                if not force_login and _sf_cookie_dict(ctx.cookies()).get("sf_u"):
                    _stage("success", "检测到该浏览器已是登录状态，直接抓取 Cookie")
                else:
                    _stage("filling", "正在填入账号密码…")
                    try:
                        page.fill("#username", username)
                        page.fill("#password", password)
                    except Exception:  # noqa: BLE001 - 结构变化时退回 placeholder
                        try:
                            page.get_by_placeholder("请输入手机号/用户名").fill(username)
                            page.get_by_placeholder("请输入密码").fill(password)
                        except Exception:
                            pass

                    _stage(
                        "waiting",
                        "请在打开的浏览器里输入图形验证码并点「登录」，"
                        f"登录成功后会自动继续（最多等 {timeout} 秒）",
                    )
                    deadline = time.time() + max(30, int(timeout))
                    logged_in = False
                    while time.time() < deadline:
                        if should_cancel and should_cancel():
                            _stage("cancelled", "已取消")
                            return {"ok": False, "error": "已取消登录"}
                        try:
                            if page.is_closed():
                                return {"ok": False, "error": "浏览器窗口被关闭，登录中止"}
                        except Exception:  # noqa: BLE001
                            pass
                        if _sf_cookie_dict(ctx.cookies()).get("sf_u"):
                            logged_in = True
                            break
                        page.wait_for_timeout(1000)

                    if not logged_in:
                        return {
                            "ok": False,
                            "error": f"等待登录超时（{timeout} 秒），未检测到登录态",
                        }
                    # 登录后可能还有异步请求落 cookie，稍等再抓
                    page.wait_for_timeout(1500)
                    _stage("success", "登录成功，正在抓取 Cookie…")

                cookies = _sf_cookie_dict(ctx.cookies())
            finally:
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    pass
    except Exception as exc:  # noqa: BLE001 - 浏览器启动失败统一兜底
        return {"ok": False, "error": f"启动浏览器失败：{exc}"}

    if not cookies.get("sf_u"):
        return {"ok": False, "error": "未抓到登录态（缺少 sf_u），请确认已成功登录"}

    _stage("saving", "正在写入账号池…")
    info = upsert_account_cookies(
        cookies, label=label or username, account_id=account_id, merge=True,
        username=username,
    )
    if not info:
        return {"ok": False, "error": "写入账号池失败"}

    _stage("done", "完成")
    return {"ok": True, "account": info}


# ---------------------------------------------------------------------------
# 请求封装
# ---------------------------------------------------------------------------
#: 赛狐「登录态失效」返回码。实测 Cookie 过期后所有网关都返回
#: ``{"code": 2001, "msg": "验证失败", "data": null}``，HTTP 仍是 200。
#: 这种响应如果被当成「空数据」处理，会把「读不到」误判成「没有」——
#: 例如广告状态全显示「未开启」、出单量全显示 0。必须显式抛错。
AUTH_ERROR_CODES = {2001, 4001, 401, 403}


def _raise_if_auth_failed(result: Dict[str, Any], path: str = "") -> None:
    """登录态失效时抛错，避免「读不到」被当成「没有」。"""
    if not isinstance(result, dict):
        return
    code = result.get("code")
    if code in AUTH_ERROR_CODES:
        msg = result.get("msg") or result.get("message") or "验证失败"
        raise RuntimeError(
            f"赛狐登录已失效（{msg}），请重新登录账号后再试"
            + (f"（接口：{path}）" if path else "")
        )


def _build_headers(content_type: str = "application/json") -> Dict[str, str]:
    """构建请求头（含 Cookie）。"""
    return {
        "Content-Type": content_type,
        "Accept": "application/json, text/plain, */*",
        "Cookie": get_cookie_header(),
        "Origin": ORIGIN,
        "Referer": f"{ORIGIN}/cpc-vue3/web/cpc-vue3/ad-create/index.html",
        "X-Language": "zh-CN",
        "User-Agent": DEFAULT_UA,
    }


def post_json(
    path: str,
    body: Dict[str, Any],
    base: str = GW_CPC,
    timeout: int = 60,
    raise_auth: bool = True,
) -> Dict[str, Any]:
    """POST JSON 请求（用于 CPC 网关下的所有广告接口）。

    自动处理 ``isinstance(d.get("data"), str)`` 的二次 JSON 反序列化。

    ``raise_auth=False`` 时不把登录失效当异常抛出，而是原样返回 ``code``，
    供登录态巡检（:func:`probe_login`）自己判断——它需要区分「过期」和
    「网络/权限问题」，不能一律抛错。
    """
    url = path if path.startswith("http") else base + "/" + path.lstrip("/")
    data = json.dumps(body).encode("utf-8")
    headers = _build_headers("application/json")

    req = urllib.request.Request(url, data=data, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)

    acc_id = _current_account_id()
    inflight = app_log.erp_begin()
    t0 = time.time()
    result_code = None
    http_status = None
    auth_fail = False
    err_txt = ""
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                http_status = getattr(resp, "status", None) or 200
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            http_status = exc.code
            body_text = ""
            try:
                body_text = exc.read().decode("utf-8")
            except Exception:
                pass
            auth_fail = exc.code in (401, 403)
            err_txt = f"HTTP {exc.code}: {exc.reason}"
            raise RuntimeError(
                f"赛狐接口 HTTP {exc.code}: {exc.reason}\nURL: {url}\n响应: {body_text[:500]}"
            ) from exc

        result = json.loads(raw)
        if isinstance(result, dict):
            result_code = result.get("code")

        # 二次反序列化 data 字符串（指南 0.2 节）
        if isinstance(result.get("data"), str):
            try:
                result["data"] = json.loads(result["data"])
            except (json.JSONDecodeError, TypeError):
                pass

        auth_fail = result_code in AUTH_ERROR_CODES
        if raise_auth:
            _raise_if_auth_failed(result, path)
        return result
    except Exception as exc:
        if not err_txt:
            err_txt = str(exc)[:200]
        raise
    finally:
        app_log.erp_end(
            path, account_id=acc_id, method="POST", http_status=http_status,
            code=result_code, ok=(not err_txt and not auth_fail),
            auth_fail=auth_fail, latency_ms=int((time.time() - t0) * 1000),
            error=err_txt, inflight=inflight,
        )


def post_form(
    url: str,
    body: Dict[str, Any],
    timeout: int = 60,
) -> Dict[str, Any]:
    """POST form-urlencoded 请求（专门用于在线商品接口）。

    必须使用 ``application/x-www-form-urlencoded`` 编码并携带完整 BASE 字典。
    """
    if not url.startswith("http"):
        url = GW_PRODUCT + "/" + url.lstrip("/")

    data = urllib.parse.urlencode(body).encode("utf-8")
    headers = _build_headers("application/x-www-form-urlencoded")
    # 商品接口的 Referer 不同
    headers["Referer"] = f"{ORIGIN}/amzup-web-main/web/product/index.html"

    req = urllib.request.Request(url, data=data, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)

    acc_id = _current_account_id()
    inflight = app_log.erp_begin()
    t0 = time.time()
    result_code = None
    http_status = None
    auth_fail = False
    err_txt = ""
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                http_status = getattr(resp, "status", None) or 200
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            http_status = exc.code
            auth_fail = exc.code in (401, 403)
            err_txt = f"HTTP {exc.code}: {exc.reason}"
            raise RuntimeError(
                f"赛狐商品接口 HTTP {exc.code}: {exc.reason}\nURL: {url}"
            ) from exc

        result = json.loads(raw)
        if isinstance(result, dict):
            result_code = result.get("code")
        if isinstance(result.get("data"), str):
            try:
                result["data"] = json.loads(result["data"])
            except (json.JSONDecodeError, TypeError):
                pass
        auth_fail = result_code in AUTH_ERROR_CODES
        return result
    except Exception as exc:
        if not err_txt:
            err_txt = str(exc)[:200]
        raise
    finally:
        app_log.erp_end(
            url, account_id=acc_id, method="POST", http_status=http_status,
            code=result_code, ok=(not err_txt and not auth_fail),
            auth_fail=auth_fail, latency_ms=int((time.time() - t0) * 1000),
            error=err_txt, inflight=inflight,
        )


def _rows(resp: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从 {data:{page:{rows:[]}}} 或 {data:{rows:[]}} 中提取行列表。"""
    data = resp.get("data") or {}
    if isinstance(data, dict):
        page = data.get("page")
        if isinstance(page, dict) and isinstance(page.get("rows"), list):
            return page["rows"]
        if isinstance(data.get("rows"), list):
            return data["rows"]
        if isinstance(data, list):
            return data
    elif isinstance(data, list):
        return data
    return []


def _total_size(resp: Dict[str, Any]) -> int:
    """读取总条数，兼容 ``data.page.totalSize`` 与 ``data.totalSize``。

    ⚠️ 商品接口 ``product/pageList`` 的 totalSize / totalPage **恒为 0**
    （即使 rows 有数据），因此分页判断不能依赖它，只能靠「本页行数 < pageSize」。
    广告接口 ``campaign/getAllCampaignData`` 的 totalSize 是可靠的。
    """
    data = resp.get("data") or {}
    if not isinstance(data, dict):
        return 0
    page = data.get("page")
    if isinstance(page, dict):
        try:
            return int(page.get("totalSize") or 0)
        except (TypeError, ValueError):
            pass
    try:
        return int(data.get("totalSize") or 0)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# 店铺自动发现（v2.1）
#   —— 赛狐没有独立的「店铺列表」接口（常见路径全部 404），
#      但广告活动接口的每行都带 ``shopId`` + ``shopName``，
#      翻几页即可拿到账号下所有「有广告活动」的店铺；
#      再用商品接口补一轮「有商品但没广告」的店铺（只有 id，用占位名）。
# ---------------------------------------------------------------------------
def discover_shops(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    max_pages: int = 12,
    page_size: int = 200,
) -> List[Dict[str, str]]:
    """自动发现当前 Cookie 账号下的全部店铺。

    返回 ``[{"shop_id": "100004", "shop_name": "店铺F-JP"}, ...]``
    """
    today = datetime.date.today()
    if not end_date:
        end_date = (today - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    if not start_date:
        start_date = (today - datetime.timedelta(days=30)).strftime("%Y-%m-%d")

    found: Dict[str, str] = {}

    # 1) 广告活动接口：拿 shopId + shopName（主来源）
    for page in range(1, max_pages + 1):
        body = {
            "shopIdList": [],          # 空 = 全账号
            "adType": "sp",
            "statusList": ["enabled", "paused", "archived"],
            "startDate": start_date,
            "endDate": end_date,
            "orderField": "adCost",
            "orderType": "desc",
            "pageNo": page,
            "pageSize": page_size,
            "fromSingle": True,
        }
        resp = post_json("campaign/getAllCampaignData", body)
        rows = _rows(resp)
        if not rows:
            break
        for r in rows:
            sid = r.get("shopId")
            if sid:
                key = str(sid)
                name = str(r.get("shopName") or "").strip()
                if key not in found or (name and not found[key]):
                    found[key] = name

        total = _total_size(resp)
        if total and page * page_size >= total:
            break
        if len(rows) < page_size:
            break
        time.sleep(0.3)

    # 2) 商品接口兜底：补充「有商品但无广告活动」的店铺（无店铺名）
    try:
        body = dict(PRODUCT_BASE_PARAMS)
        body["shopIds"] = ""
        body["pageSize"] = "200"
        body["pageNo"] = "1"
        resp = post_form(
            "https://www.sellfox.com/api/gw/sellfox/sellfox-product/sellfox/product/pageList",
            body,
        )
        for r in _rows(resp):
            sid = r.get("shopId")
            if sid:
                found.setdefault(str(sid), "")
    except Exception:
        # 兜底失败不影响主结果
        pass

    return [
        {"shop_id": sid, "shop_name": name or f"店铺{sid}"}
        for sid, name in sorted(found.items(), key=lambda kv: kv[0])
    ]


# ---------------------------------------------------------------------------
# 商品列表接口（指南 3.1 节）
# ---------------------------------------------------------------------------
def fetch_product_page(
    shop_id: str = "",
    page_no: int = 1,
    page_size: int = 200,
    search_value: str = "",
) -> Dict[str, Any]:
    """拉取一页在线商品数据（form 编码）。

    ``shop_id`` 传空字符串表示**全账号**（不限店铺）。
    返回原始响应，含 ``data.rows``（注意：totalSize 恒为 0，不可用于分页判断）。
    """
    body = dict(PRODUCT_BASE_PARAMS)
    body["shopIds"] = shop_id
    body["pageNo"] = str(page_no)
    body["pageSize"] = str(page_size)
    body["searchValue"] = search_value

    return post_form(
        "https://www.sellfox.com/api/gw/sellfox/sellfox-product/sellfox/product/pageList",
        body,
    )


def fetch_all_products(
    shop_id: str = "",
    page_size: int = 200,
    max_pages: int = 60,
) -> List[Dict[str, Any]]:
    """分页拉取全店在线商品（``shop_id`` 为空则拉全账号）。

    对应后台路径：销售 → 在线产品 → 父体/子体 → 选择店铺 → 导出核心字段。

    ⚠️ 分页停止条件：**只能**看「本页行数 < page_size」。
    商品接口的 ``totalSize`` / ``totalPage`` 恒为 0（实测 50 行数据仍是 0），
    若按 totalSize 判断会在第一页就 break，导致只抓到 200 条。
    """
    all_rows: List[Dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        resp = fetch_product_page(shop_id, page_no=page, page_size=page_size)
        rows = _rows(resp)
        if not rows:
            break
        all_rows.extend(rows)
        if len(rows) < page_size:
            break
        time.sleep(0.3)  # 礼貌延迟

    return all_rows


def parse_product_row(row: Dict[str, Any], shop_id: str, shop_name: str) -> Dict[str, Any]:
    """把赛狐商品接口返回行映射到本地 products 表字段。

    实测字段（2026-11，日本站）：
    ``asin`` / ``parentAsin`` / ``parentSku`` / ``sku`` / ``title`` /
    ``mainImage`` / ``standardPrice`` / ``landedPrice`` / ``dxmState`` /
    ``onlineStatus`` / ``isVariation``（2 = 子体）
    """
    parent_asin = row.get("parentAsin") or ""
    asin = row.get("asin") or ""
    parent_sku_raw = row.get("parentSku") or ""
    sku_raw = row.get("sku") or ""

    # 类型判定：有 parentSku 且与自身 sku 不同 → 子体
    if parent_sku_raw and sku_raw and parent_sku_raw != sku_raw:
        item_type = "子体"
    elif parent_asin and asin and parent_asin != asin:
        item_type = "子体"
    elif parent_asin and (not asin or parent_asin == asin):
        item_type = "父体"
    else:
        item_type = "单体"

    return {
        "shop_id": shop_id,
        "shop_name": shop_name,
        "item_type": item_type,
        "parent_asin": parent_asin,
        "asin": asin,
        "msku": sku_raw or parent_sku_raw,
        "sku": sku_raw,
        # 父 SKU 优先取接口的 parentSku（如 HUA226），由调用方再做前缀清洗
        "parent_sku": parent_sku_raw,
        "raw_title": row.get("title") or "",
        "clean_zh_name": "",  # 由调用方经过名词词库匹配后填充
        "price": float(row.get("standardPrice") or row.get("landedPrice") or 0),
        "image_url": (
            row.get("mainImage")
            or row.get("mainBigImage")
            or row.get("imageUrl")
            or ""
        ),
        "online_status": row.get("dxmState") or row.get("onlineStatus") or "",
    }


# ---------------------------------------------------------------------------
# 广告数据接口（指南 1.x 节）
# ---------------------------------------------------------------------------
def fetch_all_campaigns(
    shop_id: str,
    start_date: str,
    end_date: str,
    status_list: Optional[List[str]] = None,
    page_size: int = 200,
    max_pages: int = 80,
) -> List[Dict[str, Any]]:
    """获取指定店铺在日期区间内的**全部**广告活动（自动翻页）。

    对应接口：``POST campaign/getAllCampaignData``

    ⚠️ 该接口 totalSize 可靠（实测单店单日可达数百条），必须翻页；
    只取第一页会导致大量活动漏抓、搜索词覆盖率严重不足。
    """
    all_rows: List[Dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        body = {
            "shopIdList": [shop_id] if shop_id else [],
            "adType": "sp",
            "statusList": status_list or ["enabled", "paused"],
            "startDate": start_date,
            "endDate": end_date,
            "orderField": "adCost",
            "orderType": "desc",
            "pageNo": page,
            "pageSize": page_size,
            "fromSingle": True,
        }
        resp = post_json("campaign/getAllCampaignData", body)
        rows = _rows(resp)
        if not rows:
            break
        all_rows.extend(rows)

        total = _total_size(resp)
        if total and len(all_rows) >= total:
            break
        if len(rows) < page_size:
            break
        time.sleep(0.25)

    return all_rows


def fetch_campaigns_by_portfolio(
    shop_id: str,
    portfolio_id: str,
    start_date: str,
    end_date: str,
    page_size: int = 500,
    max_pages: int = 10,
) -> List[Dict[str, Any]]:
    """只拉某个**广告组合**下的活动（v2.26）。

    同一个 ``campaign/getAllCampaignData`` 接口，多传一个 ``portfolioId``
    （单数、字符串）就只返回该组合的活动，``totalSize`` 也变成组合内的条数。
    实测单店全量 4295 条要 9 页 / 13 秒，按组合拉一个 117 条的组合只要 1 页
    / 0.6 秒 —— 组合改名是逐组合预览的，这个差别很关键。

    ⚠️ 两个坑（实测）：
    - ``portfolioIdList`` / ``portfolioIds`` 传数组**不生效**，会退回全店；
    - ``statusList`` 也**不生效**，归档活动照样返回，必须调用方自己按
      ``state`` 过滤。
    """
    pid = str(portfolio_id or "").strip()
    if not pid:
        return []

    all_rows: List[Dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        body = {
            "shopIdList": [shop_id] if shop_id else [],
            "adType": "sp",
            "statusList": ["enabled", "paused"],
            "startDate": start_date,
            "endDate": end_date,
            "orderField": "adCost",
            "orderType": "desc",
            "pageNo": page,
            "pageSize": page_size,
            "fromSingle": True,
            "portfolioId": pid,
        }
        resp = post_json("campaign/getAllCampaignData", body)
        rows = _rows(resp)
        if not rows:
            break
        all_rows.extend(rows)

        total = _total_size(resp)
        if total and len(all_rows) >= total:
            break
        if len(rows) < page_size:
            break
        time.sleep(0.15)

    return all_rows


def fetch_campaign_names(
    shop_id: str,
    page_size: int = 500,
    max_pages: int = 20,
) -> List[Dict[str, Any]]:
    """只拉「活动 ID + 名字 + 组合 + 状态」（v2.26）。

    走 ``commonMultiShop/getCampaignList`` —— 每行只有 11 个字段，全店 3280 条
    活动 7 页 1 秒就拉完；相比之下 ``getAllCampaignData`` 每行 120 多个指标，
    全店要 13 秒。

    用途：批量改名前的**同店铺重名校验**（只需要名字，不需要指标）。

    ⚠️ 这个接口不返回归档活动（实测 3280 条 = 全量 4295 - 归档 1015），
    也不返回 ``startDate`` 和赛狐内部 ``id`` —— 改名本身仍要用
    :func:`fetch_campaigns_by_portfolio`。
    """
    all_rows: List[Dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        body = {
            "shopIdList": [shop_id] if shop_id else [],
            "type": "sp",
            "pageNo": page,
            "pageSize": page_size,
        }
        resp = post_json("commonMultiShop/getCampaignList", body)
        data = resp.get("data")
        rows: List[Dict[str, Any]] = []
        if isinstance(data, dict):
            for key in ("list", "rows", "records"):
                if isinstance(data.get(key), list):
                    rows = data[key]
                    break
        elif isinstance(data, list):
            rows = data
        rows = [r for r in rows if isinstance(r, dict)]
        if not rows:
            break
        all_rows.extend(rows)
        if len(rows) < page_size:
            break
        time.sleep(0.1)
    return all_rows


def fetch_ad_products(
    shop_id: str,
    campaign_ids: List[str],
    start_date: str,
    end_date: str,
    page_size: int = 500,
    max_pages: int = 20,
) -> List[Dict[str, Any]]:
    """获取活动下关联的广告产品（自动翻页）。

    对应接口：``POST multiple/adProduct/getAdProductList``
    建立 campaignId → SKU/ASIN 的映射关系。

    ⚠️ **必须传 ``shopId``（单数）**，传 ``shopIdList`` 会返回
    ``360000 您没有店铺访问权限，请联系管理员`` —— 这个报错极具误导性，
    一度被当成「接口下线」，实际只是参数名错了。换成单数后正常返回。
    """
    all_rows: List[Dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        body = {
            "type": "sp",
            "campaignIdList": campaign_ids,
            "shopId": shop_id,
            "statusList": ["enabled", "paused"],
            "startDate": start_date,
            "endDate": end_date,
            "pageNo": page,
            "pageSize": page_size,
            "orderBy": "adCost",
            "desc": True,
            "searchContents": [],
            "searchMode": "exact",
            "searchType": "asin",
            "adStrategyTypeList": [],
            "servingStatusList": [],
            "useAdvanced": False,
        }
        resp = post_json("multiple/adProduct/getAdProductList", body)
        code = resp.get("code")
        if code not in (0, "0", None):
            raise RuntimeError(
                f"广告商品映射接口返回 {code}"
                f"{(' ' + str(resp.get('msg'))) if resp.get('msg') else ''}"
                f"（店铺={shop_id}）"
            )
        rows = _rows(resp)
        if not rows:
            break
        all_rows.extend(rows)

        total = _total_size(resp)
        if total and len(all_rows) >= total:
            break
        if len(rows) < page_size:
            break
        time.sleep(0.2)

    return all_rows


def fetch_search_terms(
    shop_id: Optional[str],
    campaign_ids: List[str],
    start_date: str,
    end_date: str,
    query_type: str = "searchKeyword",
    page_size: int = 500,
    max_pages: int = 40,
) -> List[Dict[str, Any]]:
    """拉取搜索词 / 投放产生 ASIN 数据（自动翻页）。

    对应接口：``POST multiple/search/getAllSearchData``
    - ``searchQueryType = "searchKeyword"`` → 用户搜索词维度
    - ``searchQueryType = "searchAsin"``    → 投放产生 ASIN 维度（赛狐「投放」页）

    ``shop_id=None`` 时**不传 shopIdList**：实测赛狐在显式传 shopIdList 且
    该店铺不在当前 Cookie 账号下时会返回 ``360000 您没有店铺访问权限``，
    不传则正常返回全账号数据（行内自带 shopId / shopName，可按店铺分组）。

    返回行字段：``query``(搜索词或 ASIN), ``shopId``, ``shopName``,
    ``matchType``, ``targetingExpression``, ``queryType``, ``impressions``,
    ``clicks``, ``adCost``, ``adOrderNum``, ``adSale``, ``acos``, ``cvr``,
    ``adCostPerClick``(CPC), ``suggested``(建议竞价), ``price`` 等。
    """
    all_rows: List[Dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        body = {
            "orderField": "impressions",
            "orderType": "desc",
            "campaignIdList": campaign_ids,
            "adType": "sp",
            "searchQueryType": query_type,
            "statusList": ["enabled", "paused"],
            "servingStatusList": [],
            "startDate": start_date,
            "endDate": end_date,
            "pageNo": page,
            "pageSize": page_size,
            "fromSingle": True,
            "useAdvanced": False,
        }
        if shop_id:
            body["shopIdList"] = [shop_id]
        resp = post_json("multiple/search/getAllSearchData", body)
        code = resp.get("code")
        if code not in (0, "0", None):
            raise RuntimeError(
                f"赛狐接口返回 {code}: {resp.get('msg')} "
                f"（店铺={shop_id or '全账号'}, 维度={query_type}）。"
                "若提示没有店铺访问权限，通常是 Cookie 属于另一个赛狐账号，"
                "请在「同步与 Cookie 设置」重新粘贴当前赛狐页面所在账号的 Cookie。"
            )
        rows = _rows(resp)
        if not rows:
            break
        all_rows.extend(rows)

        total = _total_size(resp)
        if total and len(all_rows) >= total:
            break
        if len(rows) < page_size:
            break
        time.sleep(0.2)

    # 赛狐以 ``orderField=impressions`` 排序，大量行 impressions 相同（多为 1），
    # 排序不稳定会让同一行出现在多个分页里，同时把另一些真实行挤掉。
    # 实测单日全账号拉 725 行，跨两次请求 unique 分别只有 687 / 587。
    # 这里做行级去重，保证返回的 fetched 数量是真实去重后的行数；
    # 彻底避免漏行的办法是调用方按店铺分片（单店单日 < 500 行，不翻页）。
    return _dedup_rows(all_rows)


def _dedup_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按整行内容去重，保持首次出现顺序（应对赛狐分页重复返回）。"""
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for r in rows:
        try:
            key = json.dumps(r, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            key = repr(sorted(r.items(), key=lambda x: str(x[0])))
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def fetch_suggested_bid(
    shop_id: str, target_ids: List[str]
) -> List[Dict[str, Any]]:
    """获取投放建议竞价。

    对应接口：``POST spTarget/getSuggestedBid``
    注意：``targetIds`` 必须是逗号字符串，必须是 Amazon targetId。
    """
    body = {
        "shopId": shop_id,
        "targetIds": ",".join(target_ids),
    }
    resp = post_json("spTarget/getSuggestedBid", body)
    data = resp.get("data")
    if isinstance(data, list):
        return data
    return []


def fetch_suggested_categories(
    shop_id: str,
    asins: List[str],
    timeout: int = 30,
) -> List[Dict[str, Any]]:
    """分类 -> 建议（v2.28）。

    对应接口：``POST spTarget/suggestCategoryByAsin``（JSON）
    入参 ``{shopId, asinList: [ASIN, ...]}``，实测返回::

        {"code": 0, "data": [{"id": "251692011", "name": "手動ロースター",
                              "path": "/ホーム＆キッチン/.../手動ロースター"}]}

    即赛狐「设置商品投放 → 分类 → 建议」面板背后的接口。
    建议一次只传 1 个 ASIN（调用方按父体选出的代表子体），方便把结果
    精确归到父体上，也避免单次请求过大被限流。
    """
    asin_list = []
    for a in asins or []:
        s = str(a or "").strip().upper()
        if s and s not in asin_list:
            asin_list.append(s)
    if not asin_list:
        return []
    resp = post_json(
        "spTarget/suggestCategoryByAsin",
        {"shopId": str(shop_id or ""), "asinList": asin_list},
        timeout=timeout,
    )
    data = resp.get("data")
    if isinstance(data, dict):
        for key in ("rows", "list", "records", "categories"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if not isinstance(data, list):
        return []
    return [r for r in data if isinstance(r, dict)]


def search_categories(
    shop_id: str,
    keyword: str,
    marketplace_id: str = JP_MARKETPLACE_ID,
    page_no: int = 1,
    page_size: int = 20,
    timeout: int = 30,
) -> Dict[str, Any]:
    """分类 -> 搜索（v2.28）。

    对应接口：``POST cpc/targetCategory/searchCategoriesByKeyword``（form）
    入参 ``{pageNo, pageSize, shopId, marketplaceId, keyword}``，
    返回 ``{pageNo, pageSize, totalPage, totalSize, rows:[{id, path, name}]}``。
    这是赛狐「商品投放 → 分类 → 搜索」面板背后的接口，用于在系统建议之外
    手动补充类目。
    """
    kw = str(keyword or "").strip()
    if not kw:
        return {"rows": [], "total": 0, "page_no": int(page_no or 1)}
    body = {
        "pageNo": int(page_no or 1),
        "pageSize": int(page_size or 20),
        "shopId": str(shop_id or ""),
        "marketplaceId": str(marketplace_id or JP_MARKETPLACE_ID),
        "keyword": kw,
    }
    resp = post_form(
        GW_CPC + "/cpc/targetCategory/searchCategoriesByKeyword",
        body,
        timeout=timeout,
    )
    data = resp.get("data") or {}
    rows: List[Dict[str, Any]] = []
    total = 0
    if isinstance(data, dict):
        rows = data.get("rows") or []
        total = int(data.get("totalSize") or data.get("total") or len(rows))
    elif isinstance(data, list):
        rows = data
        total = len(rows)
    return {
        "rows": [r for r in rows if isinstance(r, dict)],
        "total": total,
        "page_no": int(data.get("pageNo") or page_no) if isinstance(data, dict) else int(page_no or 1),
    }


# ---------------------------------------------------------------------------
# SP 广告创建接口（sellfox_sp_create_api.md 第 2 节）
# ---------------------------------------------------------------------------
def create_sp_ad(payload: Dict[str, Any]) -> Dict[str, Any]:
    """创建 SP 广告活动（通用入口）。

    对应接口：``POST ad/sp/create``
    - JSON 请求体，三段结构：spCampaignInfo + spGroupInfo + spTargetInfo
    - 鉴权：仅 Cookie，不需要签名头
    - 非幂等：每次调用都新建

    返回响应体，调用方需检查根 ``code=0`` 且各子模块 ``Resp.code=0``。
    """
    return post_json("ad/sp/create", payload)


def build_auto_ad_payload(
    shop_id: str,
    campaign_name: str,
    daily_budget: str = "100",
    start_date: str = "",
    end_date: str = "",
    portfolio_id: str = "",
    strategy: str = "legacyForSales",
    default_bid: str = "25",
    bid_close: str = "25",
    bid_loose: str = "20",
    bid_sub: str = "25",
    bid_comp: str = "20",
    products: Optional[List[Dict[str, Any]]] = None,
    placement_top: Optional[str] = None,
    placement_product_page: Optional[str] = None,
    placement_rest_of_search: Optional[str] = None,
    campaign_site: str = "amazonAll",
    placement_business: Optional[str] = None,
) -> Dict[str, Any]:
    """构建自动投放 SP 广告的请求体。

    ``strategy`` 枚举：
    - ``autoForSales`` — 动态竞价-提高和降低
    - ``legacyForSales`` — 动态竞价-只降低
    - ``manual`` — 固定竞价

    ``campaign_site`` 枚举（亚马逊后台的「站点」，三选一）：
    - ``amazonAll`` — 亚马逊及其他网站：站内（含企业购平台）+ 站外精选网站/App
    - ``amazonBusiness`` — 亚马逊企业购：B2B 方案，只触达企业采购客户
    - ``amazonHaul`` — 亚马逊 Haul：只触达 Haul 低价商城的顾客

    广告位随站点变化，这是亚马逊侧的硬规则：

    - ``amazonAll``    → 顶部 / 商品页 / 其余搜索页 三个普通广告位
    - ``amazonBusiness`` → 只有「企业购」一个，三个普通广告位必须留空
    - ``amazonHaul``   → 不提交任何广告位（Haul 商城没有这三个位置）

    企业购仅部分站点支持（美加墨德英法意西印日），JP 在支持范围内。
    """
    is_business = campaign_site == "amazonBusiness"
    is_haul = campaign_site == "amazonHaul"
    # 企业购 / Haul 都不走三个普通广告位
    use_normal_placements = not (is_business or is_haul)
    today = start_date or time.strftime("%Y-%m-%d")
    return {
        "shopId": shop_id,
        "marketplaceId": JP_MARKETPLACE_ID,
        "spCampaignInfo": {
            "campaignId": "",
            "startDateStr": today,
            "endDateStr": end_date,
            "dailyBudget": str(daily_budget),
            "targetingType": "auto",
            "strategy": strategy,
            "placementTop": placement_top if use_normal_placements else None,
            "placementProductPage": placement_product_page if use_normal_placements else None,
            "placementRestOfSearch": placement_rest_of_search if use_normal_placements else None,
            "placementSiteAmazonBusiness": placement_business if is_business else None,
            "creativeBidPercentage": None,
            "campaignSite": campaign_site,
            "name": campaign_name,
            "portfolioId": portfolio_id,
            "audienceId": "",
            "audienceBidPercentage": "",
            "defaultAudience": False,
        },
        "spGroupInfo": {
            "groupId": "",
            "defaultBid": str(default_bid),
            "name": campaign_name,
            "products": products or [],
        },
        "spTargetInfo": {
            "autoTarget": True,
            "keywordTarget": False,
            "queryHighRelMatchesState": True,
            "queryHighRelMatchesBid": str(bid_close),
            "queryBroadRelMatchesState": True,
            "queryBroadRelMatchesBid": str(bid_loose),
            "asinSubstituteRelatedState": True,
            "asinSubstituteRelatedBid": str(bid_sub),
            "asinAccessoryRelatedState": True,
            "asinAccessoryRelatedBid": str(bid_comp),
            "keywords": [],
            "targetings": [],
            "neKeywords": [],
            "neTargetings": [],
        },
    }


def build_manual_ad_payload(
    shop_id: str,
    campaign_name: str,
    group_name: str,
    daily_budget: str = "100",
    start_date: str = "",
    end_date: str = "",
    portfolio_id: str = "",
    strategy: str = "legacyForSales",
    default_bid: str = "25",
    keywords: Optional[List[Dict[str, Any]]] = None,
    products: Optional[List[Dict[str, Any]]] = None,
    placement_top: Optional[str] = None,
    placement_product_page: Optional[str] = None,
    placement_rest_of_search: Optional[str] = None,
    keyword_target: bool = True,
    targetings: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """构建手动投放 SP 广告的请求体。

    ``keywords`` 格式：``[{"keywordText": "dog cage", "matchType": "exact", "bid": "15"}]``
    ``matchType`` 枚举：``exact`` / ``phrase`` / ``broad`` / ``theme``

    赛狐的 ``keywordTarget`` 是**二选一开关**：
    - ``True``  + ``keywords[]``  → 关键词投放面板
    - ``False`` + ``targetings[]`` → 商品投放（ASIN）面板

    因此同一个活动不能同时提交两类投放；调用方需自行拆分（见 main.py）。
    ``targetings`` 项格式：``[{"type": "asin", "asin": "B0XXXXXXXX", "bid": "25"}]``
    """
    today = start_date or time.strftime("%Y-%m-%d")
    return {
        "shopId": shop_id,
        "marketplaceId": JP_MARKETPLACE_ID,
        "spCampaignInfo": {
            "campaignId": "",
            "startDateStr": today,
            "endDateStr": end_date,
            "dailyBudget": str(daily_budget),
            "targetingType": "manual",
            "strategy": strategy,
            "placementTop": placement_top,
            "placementProductPage": placement_product_page,
            "placementRestOfSearch": placement_rest_of_search,
            "placementSiteAmazonBusiness": None,
            "creativeBidPercentage": None,
            "campaignSite": "amazonAll",
            "name": campaign_name,
            "portfolioId": portfolio_id,
            "audienceId": "",
            "audienceBidPercentage": "",
            "defaultAudience": False,
        },
        "spGroupInfo": {
            "groupId": "",
            "defaultBid": str(default_bid),
            "name": group_name,
            "products": products or [],
        },
        "spTargetInfo": {
            "autoTarget": False,
            "keywordTarget": bool(keyword_target),
            "queryHighRelMatchesState": True,
            "queryHighRelMatchesBid": "",
            "queryBroadRelMatchesState": True,
            "queryBroadRelMatchesBid": "",
            "asinSubstituteRelatedState": True,
            "asinSubstituteRelatedBid": "",
            "asinAccessoryRelatedState": True,
            "asinAccessoryRelatedBid": "",
            "keywords": keywords or [],
            "targetings": targetings or [],
            "neKeywords": [],
            "neTargetings": [],
        },
    }


def check_create_result(resp: Dict[str, Any]) -> Dict[str, Any]:
    """检查创建结果，返回结构化的成功/失败信息。

    判读规则：根 ``code=0`` 且各子模块 ``Resp.code=0`` 才算对应部分成功。
    """
    root_code = resp.get("code", -1)
    root_msg = resp.get("msg", "")
    data = resp.get("data") or {}

    result = {
        "success": root_code == 0,
        "root_code": root_code,
        "root_msg": root_msg,
        "campaign_id": "",
        "ad_group_id": "",
        "target_count": 0,
        "target_success": 0,
        "errors": [],
    }

    if root_code != 0:
        result["errors"].append(f"根响应 code={root_code}, msg={root_msg}")
        if root_code == 2001:
            result["errors"].append("Cookie 过期，请重新获取登录态")
        return result

    # 检查各子模块
    campaign_resp = data.get("campaignResp") or {}
    group_resp = data.get("groupResp") or {}
    target_resp = data.get("targetResp") or {}

    def _err_msg(resp: Dict[str, Any]) -> str:
        """子模块的错误文案字段名不统一：实测活动是 campaignErrMsg，投放是 errMsg。"""
        for k in ("errMsg", "campaignErrMsg", "groupErrMsg", "targetErrMsg", "errorMsg"):
            v = resp.get(k)
            if v:
                return str(v)
        return ""

    if campaign_resp.get("code", -1) != 0:
        result["errors"].append(
            f"活动创建失败: code={campaign_resp.get('code')}, msg={_err_msg(campaign_resp)}"
        )
    else:
        result["campaign_id"] = campaign_resp.get("campaignId", "")

    if group_resp.get("code", -1) != 0:
        result["errors"].append(
            f"广告组创建失败: code={group_resp.get('code')}, msg={_err_msg(group_resp)}"
        )
    else:
        result["ad_group_id"] = group_resp.get("adGroupId", "")

    target_list = target_resp.get("targetList") or []
    result["target_count"] = len(target_list)
    for i, t in enumerate(target_list):
        if t.get("code", -1) != 0:
            result["errors"].append(
                f"投放 {i} 创建失败: code={t.get('code')}, msg={_err_msg(t)}"
            )
        else:
            result["target_success"] += 1

    result["success"] = len(result["errors"]) == 0
    return result


# ---------------------------------------------------------------------------
# 批量创建：1 活动 + N 广告组（sellfox_sp_create_api.md 第 11 节）
# ---------------------------------------------------------------------------
def create_campaign_with_multiple_groups(
    shop_id: str,
    campaign_name: str,
    groups: List[Dict[str, Any]],
    daily_budget: str = "300",
    start_date: str = "",
    end_date: str = "",
    portfolio_id: str = "",
    strategy: str = "legacyForSales",
    interval_sec: float = 2.0,
) -> List[Dict[str, Any]]:
    """创建 1 个活动 + N 个广告组（第 1 次建活动+组1，后续追加组）。

    ``groups`` 每项格式：``{"name": "GR1", "default_bid": "20", "products": [...], "keywords": [...]}``

    返回每个组的创建结果列表。
    """
    results: List[Dict[str, Any]] = []
    campaign_id = ""

    for i, g in enumerate(groups):
        if i == 0:
            # 第 1 次：建活动 + 第 1 组
            payload = build_auto_ad_payload(
                shop_id=shop_id,
                campaign_name=campaign_name,
                daily_budget=daily_budget,
                start_date=start_date,
                end_date=end_date,
                portfolio_id=portfolio_id,
                strategy=strategy,
                default_bid=g.get("default_bid", "25"),
                products=g.get("products", []),
            )
        else:
            # 后续：追加组（campaignId 填已有活动 ID）
            today = start_date or time.strftime("%Y-%m-%d")
            payload = {
                "shopId": shop_id,
                "marketplaceId": JP_MARKETPLACE_ID,
                "spCampaignInfo": {
                    "campaignId": campaign_id,
                    "startDateStr": "",
                    "endDateStr": "",
                    "dailyBudget": str(daily_budget),
                    "targetingType": "auto",
                    "strategy": strategy,
                    "placementTop": None,
                    "placementProductPage": None,
                    "placementRestOfSearch": None,
                    "placementSiteAmazonBusiness": None,
                    "creativeBidPercentage": None,
                    "campaignSite": "amazonAll",
                    "name": "",
                    "portfolioId": "",
                    "audienceId": "",
                    "audienceBidPercentage": "",
                    "defaultAudience": False,
                    "offAmazonBudgetControlStrategy": None,
                },
                "spGroupInfo": {
                    "groupId": "",
                    "defaultBid": str(g.get("default_bid", "25")),
                    "name": g.get("name", f"GR_{i+1}"),
                    "products": g.get("products", []),
                },
                "spTargetInfo": {
                    "autoTarget": True,
                    "keywordTarget": False,
                    "queryHighRelMatchesState": True,
                    "queryHighRelMatchesBid": str(g.get("bid_close", "25")),
                    "queryBroadRelMatchesState": True,
                    "queryBroadRelMatchesBid": str(g.get("bid_loose", "20")),
                    "asinSubstituteRelatedState": True,
                    "asinSubstituteRelatedBid": str(g.get("bid_sub", "25")),
                    "asinAccessoryRelatedState": True,
                    "asinAccessoryRelatedBid": str(g.get("bid_comp", "20")),
                    "keywords": [],
                    "targetings": [],
                    "neKeywords": [],
                    "neTargetings": [],
                },
            }

        resp = create_sp_ad(payload)
        check_result = check_create_result(resp)
        check_result["group_name"] = g.get("name", f"GR_{i+1}")
        check_result["group_index"] = i

        if i == 0 and check_result["campaign_id"]:
            campaign_id = check_result["campaign_id"]

        results.append(check_result)

        if i < len(groups) - 1:
            time.sleep(interval_sec)

    return results


# ---------------------------------------------------------------------------
# 二次过滤校验（指南 0.3 节）
# ---------------------------------------------------------------------------
def filter_campaigns_by_status(
    campaigns: List[Dict[str, Any]],
    status_list: List[str],
) -> List[Dict[str, Any]]:
    """二次过滤活动列表（接口 statusList 不严格生效）。"""
    if not status_list:
        return campaigns
    return [c for c in campaigns if c.get("state") in status_list]


def filter_search_terms_by_date(
    rows: List[Dict[str, Any]],
    target_date: str,
) -> List[Dict[str, Any]]:
    """二次过滤搜索词数据（确保日期精确匹配）。"""
    return [r for r in rows if r.get("reportDate") == target_date or not target_date]


# ---------------------------------------------------------------------------
# 活动开关（v2.25）：产品总览里「暂停广告」用
# ---------------------------------------------------------------------------
#: 实测路径。注意不是 ``spCampaign/updateState`` —— 那个是旧版猜的，
#: 真实接口在 ``adCampaign/sp/updateState``（从赛狐前端 ad-manage 包里翻出来的）。
_STATE_PATH = "adCampaign/sp/updateState"
#: 成功码。这个接口成功时 ``code=0``、``data=null``。
_STATE_OK_CODES = (0, "0")


def _state_ok(resp: Dict[str, Any]) -> bool:
    """判断开关接口是否成功。"""
    return isinstance(resp, dict) and resp.get("code") in _STATE_OK_CODES


def set_campaign_state(
    campaign_ids: List[str],
    state: str = "paused",
    shop_id: str = "",
    interval_sec: float = 0.15,
) -> Dict[str, Any]:
    """批量把广告活动改成指定状态（``paused`` / ``enabled``）。

    对应接口：``POST adCampaign/sp/updateState``（CPC 网关）。

    ⚠️ 入参 ``campaignId`` 是**亚马逊 campaignId**（15 位，如
    ``269498970617677``），**不是**赛狐内部 ``id``（14 位）。
    传内部 ID 会返回「对象不存在」—— 这一点已用真实活动双向验证过。

    逐个调用而不是一次传数组：接口只接受单个 ``campaignId``，传数组会整批
    报「广告活动ID不能为空」。逐个调用还能把失败原因精确到某个活动，
    不会一条失败就全黑。

    Returns:
        ``{"ok", "state", "total", "success": [id], "failed": [{"id","error"}]}``。
        ``ok`` 表示**全部成功**；部分成功时为 False 但 success 里仍有成功的 id。
    """
    ids = [str(c or "").strip() for c in (campaign_ids or [])]
    ids = list(dict.fromkeys(c for c in ids if c))
    state = str(state or "paused").strip().lower()
    if not ids:
        return {"ok": False, "state": state, "total": 0, "success": [],
                "failed": [], "error": "没有要修改的活动"}
    if state not in ("paused", "enabled"):
        return {"ok": False, "state": state, "total": len(ids), "success": [],
                "failed": [], "error": f"不支持的状态：{state}"}

    success: List[str] = []
    failed: List[Dict[str, str]] = []

    for idx, cid in enumerate(ids):
        if idx:
            time.sleep(max(0.0, interval_sec))
        body: Dict[str, Any] = {"campaignId": cid, "state": state}
        if shop_id:
            body["shopId"] = shop_id
        try:
            resp = post_json(_STATE_PATH, body)
        except Exception as exc:  # noqa: BLE001 - 单个失败不影响其余
            failed.append({"id": cid, "error": str(exc)[:200]})
            continue
        if _state_ok(resp):
            success.append(cid)
        else:
            msg = str(resp.get("msg") or resp.get("message") or "").strip()
            failed.append({"id": cid, "error": (msg or f"code={resp.get('code')}")[:200]})

    return {
        "ok": not failed,
        "state": state,
        "total": len(ids),
        "success": success,
        "failed": failed,
    }


# ---------------------------------------------------------------------------
# 活动改名（v2.26）：广告组合客单价排名 → 批量改名用
# ---------------------------------------------------------------------------
#: 实测路径（从赛狐前端 ``ads-management`` 包里翻出来的，和 updateState 同网关）。
#: 注意是 **form 编码**（前端用的是 ``postForm``），不是 JSON。
_RENAME_PATH = "spCampaign/updateName"
#: 成功码。成功时 ``code=0``、``data=null``；id 不存在返回 ``360000 对象不存在``。
_RENAME_OK_CODES = (0, "0")
#: 改名是写操作，并发打接口必被限流。全局串行 + 间隔，和 set_campaign_state 一致。
_RENAME_LOCK = threading.Lock()


def rename_campaign(
    shop_id: str,
    campaign_id: str,
    name: str,
    internal_id: str = "",
    timeout: int = 60,
) -> Dict[str, Any]:
    """把单个广告活动改成新名字。

    Args:
        shop_id: 店铺 ID
        campaign_id: 亚马逊 ``campaignId``（15 位），仅用于回显 / 日志
        name: 新活动名
        internal_id: 赛狐内部 ``id``（如 ``10622998650``）。**接口认的是这个**，
            不是亚马逊 campaignId —— 实测传亚马逊 ID 会返回「对象不存在」。

    Returns:
        ``{"ok": bool, "id": 亚马逊ID, "error": "..."}``

    ⚠️ 亚马逊活动名上限 128 字符，超了会被后台截断或直接报错，调用方先校验。
    """
    cid = str(campaign_id or "").strip()
    iid = str(internal_id or "").strip()
    new_name = str(name or "").strip()
    if not iid:
        # 宁可不动，也不能拿亚马逊 ID 去顶内部 ID —— 万一哪天接口接受了，
        # 改的就是另一个活动了。
        return {"ok": False, "id": cid, "error": "缺少赛狐内部活动 ID，无法改名"}
    if not new_name:
        return {"ok": False, "id": cid, "error": "新活动名为空"}

    body = {"shopId": str(shop_id or "").strip(), "id": iid, "name": new_name}
    try:
        resp = post_form(f"{GW_CPC}/{_RENAME_PATH}", body, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - 网络/网关异常统一降级
        return {"ok": False, "id": cid, "error": str(exc)[:200]}

    if isinstance(resp, dict) and resp.get("code") in _RENAME_OK_CODES:
        return {"ok": True, "id": cid, "error": ""}
    msg = ""
    if isinstance(resp, dict):
        msg = str(resp.get("msg") or resp.get("message") or "").strip()
        if not msg:
            msg = f"code={resp.get('code')}"
    return {"ok": False, "id": cid, "error": msg[:200]}


def rename_campaigns(
    shop_id: str,
    items: List[Dict[str, Any]],
    interval_sec: float = 0.3,
) -> Dict[str, Any]:
    """批量改名（**串行 + 限速**，绝不并发）。

    Args:
        items: ``[{"campaign_id", "internal_id", "name", "old_name"}]``

    Returns:
        ``{"ok", "total", "success": [{...}], "failed": [{...,"error"}]}``
        ``ok`` 表示全部成功；部分成功时 success / failed 都非空。
    """
    results: List[Dict[str, Any]] = []
    success: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []

    with _RENAME_LOCK:
        for idx, item in enumerate(items or []):
            if idx:
                time.sleep(max(0.0, interval_sec))
            row = dict(item or {})
            res = rename_campaign(
                shop_id=shop_id,
                campaign_id=row.get("campaign_id") or "",
                name=row.get("name") or "",
                internal_id=row.get("internal_id") or "",
            )
            out = {
                "campaign_id": str(row.get("campaign_id") or ""),
                "internal_id": str(row.get("internal_id") or ""),
                "old_name": str(row.get("old_name") or ""),
                "new_name": str(row.get("name") or ""),
                "ok": bool(res.get("ok")),
                "error": res.get("error") or "",
            }
            results.append(out)
            (success if out["ok"] else failed).append(out)

    return {
        "ok": not failed,
        "total": len(results),
        "success": success,
        "failed": failed,
        "results": results,
    }

