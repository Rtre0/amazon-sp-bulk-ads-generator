# -*- coding: utf-8 -*-
"""西柚洞察（xydc）MCP 客户端 + 本地缓存 + 额度守卫（v2.32）。

只被后端预筛队列按需调用（前端不直连 MCP）：
- 走 MCP Streamable HTTP（``POST https://mcp.xydc.com/mcp``），Bearer Token 来自
  环境变量 ``XYDC_MCP_TOKEN``，否则读 ``~/.workbuddy-ai/mcp.json`` 里的 ``xydc-mcp``；
- 本地缓存表 ``xiyou_cache``：``tool + params_hash`` 唯一，翻译永久缓存，
  关键词指标 / 关键词反查 ASIN / ASIN 信息缓存 14 天；
- 本地用量表 ``xiyou_usage``：每次真实调用记一条（含返回的 cost_credits），
  用于按周 / 按月额度守卫，避免把免费公测额度一次跑光。

工具成本（按西柚文档与实测）：
- ``translate_keywords``      每次 2 credits（1~100 词）
- ``get_keyword_info``        每 10 词 1 credit（向上取整）
- ``get_keyword_asin_analysis`` 每词 1 credit
- ``get_asin_info``           每个 ASIN 2 credits
- ``get_account_credit_quota`` 免费
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

import httpx

from core import database as db

MCP_URL = "https://mcp.xydc.com/mcp"
DEFAULT_WEEKLY_LIMIT = 10000.0
DEFAULT_MONTHLY_LIMIT = 30000.0
DEFAULT_RUN_BUDGET = 800.0

#: 缓存有效期（天）；None = 永久
CACHE_TTL_DAYS: Dict[str, Optional[int]] = {
    "translate_keywords": None,
    "get_keyword_info": 14,
    "get_keyword_asin_analysis": 14,
    "get_asin_info": 14,
    "get_account_credit_quota": 0,
}

_LOCK = threading.Lock()
_CLIENT_CACHE: Dict[str, "XiyouClient"] = {}


def ensure_schema(conn: Any) -> None:
    """建缓存表与用量表（幂等）。"""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS xiyou_cache (
            tool          TEXT NOT NULL,
            params_hash   TEXT NOT NULL,
            params_json   TEXT NOT NULL DEFAULT '',
            result_json   TEXT NOT NULL DEFAULT '',
            credits       REAL NOT NULL DEFAULT 0,
            created_at    TEXT NOT NULL DEFAULT '',
            expires_at    TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (tool, params_hash)
        );
        CREATE TABLE IF NOT EXISTS xiyou_usage (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at    TEXT NOT NULL DEFAULT '',
            tool          TEXT NOT NULL DEFAULT '',
            credits       REAL NOT NULL DEFAULT 0,
            items         INTEGER NOT NULL DEFAULT 0,
            ok            INTEGER NOT NULL DEFAULT 1,
            error         TEXT NOT NULL DEFAULT '',
            run_id        TEXT NOT NULL DEFAULT '',
            params_json   TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.commit()


def _now() -> datetime.datetime:
    return datetime.datetime.now()


def _now_iso() -> str:
    return _now().isoformat(timespec="seconds")


def _parse_iso(value: str) -> Optional[datetime.datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _resolve_token(token: Optional[str] = None) -> str:
    if token:
        return str(token).strip()
    env = (os.environ.get("XYDC_MCP_TOKEN") or "").strip()
    if env:
        return env
    path = os.path.join(os.path.expanduser("~"), ".workbuddy-ai", "mcp.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        auth = (((data.get("mcpServers") or {}).get("xydc-mcp") or {}).get("headers") or {}).get(
            "Authorization", ""
        )
        return str(auth).replace("Bearer", "").strip()
    except Exception:  # noqa: BLE001
        return ""


def estimate_cost(tool: str, args: Dict[str, Any]) -> float:
    """按西柚计费规则估算本次调用消耗（用于额度守卫；真实值以返回 cost_credits 为准）。"""
    if tool == "translate_keywords":
        words = args.get("keywords") or []
        batches = max(1, math.ceil(len(words) / 100.0))
        return 2.0 * batches
    if tool == "get_keyword_info":
        words = args.get("keywords") or []
        return float(max(1, math.ceil(len(words) / 10.0)))
    if tool == "get_keyword_asin_analysis":
        return 1.0
    if tool == "get_asin_info":
        asins = args.get("asins") or []
        return 2.0 * len(asins)
    return 0.0


def _strip_meta(args: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in (args or {}).items() if k not in ("user_task", "intent_summary")}


def _params_hash(tool: str, args: Dict[str, Any]) -> str:
    body = json.dumps(_strip_meta(args), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(f"{tool}|{body}".encode("utf-8")).hexdigest()


def _parse_response(resp: httpx.Response) -> Dict[str, Any]:
    """解析 MCP Streamable HTTP 响应（可能是 JSON 或 SSE）。"""
    ctype = resp.headers.get("content-type", "")
    text = resp.text or ""
    payload: Any = None
    if "text/event-stream" in ctype:
        events = []
        for line in text.splitlines():
            if line.startswith("data:"):
                try:
                    events.append(json.loads(line[5:].strip()))
                except ValueError:
                    pass
        payload = events[0] if events else {}
    else:
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
    if isinstance(payload, list):
        payload = payload[0] if payload else {}
    if not isinstance(payload, dict):
        return {"ok": False, "error": f"响应格式异常: {text[:120]}"}
    if payload.get("error"):
        err = payload["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        return {"ok": False, "error": str(msg or err)}
    result = payload.get("result") or {}
    sc = result.get("structuredContent")
    if not isinstance(sc, dict):
        # 有些代理只把 JSON 塞在 content[0].text 里
        try:
            content = result.get("content") or []
            sc = json.loads(content[0].get("text") or "{}") if content else {}
        except Exception:  # noqa: BLE001
            sc = {}
    status = sc.get("status")
    data = sc.get("data")
    cost = float(sc.get("cost_credits") or 0)
    if status not in (None, 200):
        msg = ""
        if isinstance(data, dict):
            msg = str(data.get("message") or data.get("error") or "")
        return {"ok": False, "error": msg or f"西柚返回 status={status}", "credits": cost}
    if result.get("isError"):
        msg = ""
        try:
            msg = str((result.get("content") or [{}])[0].get("text") or "")
        except Exception:  # noqa: BLE001
            msg = ""
        return {"ok": False, "error": msg[:200] or "西柚工具调用失败", "credits": cost}
    return {"ok": True, "data": data, "credits": cost}


def _week_start(now: Optional[datetime.datetime] = None) -> datetime.datetime:
    now = now or _now()
    monday = now - datetime.timedelta(days=now.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0)


def _month_start(now: Optional[datetime.datetime] = None) -> datetime.datetime:
    now = now or _now()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def usage_summary(conn: Any, now: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """本地记录的周 / 月额度使用情况。"""
    now = now or _now()
    wk = _week_start(now).isoformat(timespec="seconds")
    mo = _month_start(now).isoformat(timespec="seconds")
    try:
        row_w = conn.execute(
            "SELECT COALESCE(SUM(credits),0) AS c, COUNT(*) AS n FROM xiyou_usage "
            "WHERE created_at >= ? AND ok=1",
            (wk,),
        ).fetchone()
        row_m = conn.execute(
            "SELECT COALESCE(SUM(credits),0) AS c, COUNT(*) AS n FROM xiyou_usage "
            "WHERE created_at >= ? AND ok=1",
            (mo,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return {"week_used": 0.0, "month_used": 0.0, "week_limit": DEFAULT_WEEKLY_LIMIT,
                "month_limit": DEFAULT_MONTHLY_LIMIT, "week_remaining": DEFAULT_WEEKLY_LIMIT,
                "month_remaining": DEFAULT_MONTHLY_LIMIT}
    week_used = float(row_w["c"] or 0) if row_w is not None else 0.0
    month_used = float(row_m["c"] or 0) if row_m is not None else 0.0
    week_limit = float(os.environ.get("XYDC_WEEKLY_LIMIT") or DEFAULT_WEEKLY_LIMIT)
    month_limit = float(os.environ.get("XYDC_MONTHLY_LIMIT") or DEFAULT_MONTHLY_LIMIT)
    return {
        "week_used": round(week_used, 2),
        "month_used": round(month_used, 2),
        "week_limit": week_limit,
        "month_limit": month_limit,
        "week_remaining": round(max(0.0, week_limit - week_used), 2),
        "month_remaining": round(max(0.0, month_limit - month_used), 2),
        "week_reset": (_week_start(now) + datetime.timedelta(days=7)).isoformat(timespec="seconds"),
        "month_reset": (_month_start(now) + datetime.timedelta(days=32)).replace(day=1).isoformat(timespec="seconds"),
    }


class XiyouClient:
    """带缓存与额度守卫的西柚 MCP 客户端。"""

    def __init__(
        self,
        conn: Any = None,
        token: Optional[str] = None,
        run_budget: float = DEFAULT_RUN_BUDGET,
        user_task: str = "",
        intent_summary: str = "",
        timeout: float = 90.0,
    ):
        self.conn = conn or db.get_conn()
        self.token = _resolve_token(token)
        self.run_budget = float(run_budget if run_budget and run_budget > 0 else DEFAULT_RUN_BUDGET)
        self.user_task = user_task or "按每周广告预筛队列补全候选关键词的中文翻译、基础指标与竞品结构，供人工审批"
        self.intent_summary = intent_summary or "每周预筛队列候选词补全（翻译/搜索量/建议竞价/FBM 参考）"
        self.timeout = timeout
        self.run_id = f"{int(_now().timestamp())}"
        self.spent_run = 0.0
        self.calls = 0
        self.cache_hits = 0
        self.credits_cached = 0.0
        self.skipped: List[Dict[str, Any]] = []
        self.errors: List[str] = []
        self._client: Optional[httpx.Client] = None
        self._initialized = False
        self._id = 0
        self._schema_ready = False

    # ---- 基础设施 ----
    def _ensure(self) -> None:
        if not self._schema_ready:
            ensure_schema(self.conn)
            self._schema_ready = True

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=self.timeout, trust_env=False)
        return self._client

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
            self._client = None
            self._initialized = False

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }

    def _initialize(self) -> None:
        if self._initialized:
            return
        if not self.token:
            raise RuntimeError("缺少西柚 MCP Token（设置 XYDC_MCP_TOKEN 或在 mcp.json 配置 xydc-mcp）")
        c = self._http()
        resp = c.post(
            MCP_URL,
            headers=self._headers(),
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "sellfox-ads-workbench", "version": "2.32"},
                },
            },
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"西柚 MCP 初始化失败 HTTP {resp.status_code}")
        c.post(
            MCP_URL,
            headers=self._headers(),
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        self._initialized = True

    def _raw_call(self, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        self._initialize()
        self._id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": self._id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }
        resp = self._http().post(MCP_URL, headers=self._headers(), json=payload)
        if resp.status_code >= 400:
            return {"ok": False, "error": f"西柚 MCP HTTP {resp.status_code}: {resp.text[:120]}"}
        return _parse_response(resp)

    # ---- 缓存 ----
    def _cache_get(self, tool: str, phash: str) -> Optional[Dict[str, Any]]:
        try:
            row = self.conn.execute(
                "SELECT result_json, credits, expires_at FROM xiyou_cache WHERE tool=? AND params_hash=?",
                (tool, phash),
            ).fetchone()
        except Exception:  # noqa: BLE001
            return None
        if row is None:
            return None
        exp = _parse_iso(row["expires_at"])
        if exp is not None and exp < _now():
            return None
        try:
            data = json.loads(row["result_json"] or "{}")
        except ValueError:
            return None
        return {"data": data, "credits": float(row["credits"] or 0)}

    def _cache_put(self, tool: str, phash: str, args: Dict[str, Any], data: Any, credits: float) -> None:
        ttl = CACHE_TTL_DAYS.get(tool, 14)
        now = _now()
        expires = "" if ttl is None else (now + datetime.timedelta(days=ttl)).isoformat(timespec="seconds")
        try:
            self.conn.execute(
                "INSERT INTO xiyou_cache (tool, params_hash, params_json, result_json, credits, created_at, expires_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(tool, params_hash) DO UPDATE SET "
                "params_json=excluded.params_json, result_json=excluded.result_json, credits=excluded.credits, "
                "created_at=excluded.created_at, expires_at=excluded.expires_at",
                (
                    tool, phash,
                    json.dumps(_strip_meta(args), ensure_ascii=False),
                    json.dumps(data, ensure_ascii=False),
                    float(credits or 0), now.isoformat(timespec="seconds"), expires,
                ),
            )
            self.conn.commit()
        except Exception as exc:  # noqa: BLE001
            self.errors.append(f"写入 xiyou_cache 失败：{exc}")

    def _record_usage(self, tool: str, credits: float, items: int, ok: bool, error: str,
                      args: Dict[str, Any]) -> None:
        try:
            self.conn.execute(
                "INSERT INTO xiyou_usage (created_at, tool, credits, items, ok, error, run_id, params_json) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    _now_iso(), tool, float(credits or 0), int(items or 0), 1 if ok else 0,
                    str(error or "")[:300], self.run_id,
                    json.dumps(_strip_meta(args), ensure_ascii=False)[:1000],
                ),
            )
            self.conn.commit()
        except Exception:  # noqa: BLE001
            pass

    # ---- 守卫 + 调用 ----
    def _guard(self, tool: str, est: float) -> Optional[str]:
        """额度 / 预算守卫；返回拒绝原因（None = 放行）。"""
        if est <= 0:
            return None
        if self.spent_run + est > self.run_budget + 1e-6:
            return f"本次运行预算不足（已用 {self.spent_run:.0f} / 预算 {self.run_budget:.0f}，本次需 {est:.0f}）"
        q = usage_summary(self.conn)
        if est > q["week_remaining"]:
            return f"周额度不足（剩 {q['week_remaining']:.0f}，本次需 {est:.0f}）"
        if est > q["month_remaining"]:
            return f"月额度不足（剩 {q['month_remaining']:.0f}，本次需 {est:.0f}）"
        return None

    def call(self, tool: str, args: Dict[str, Any], force: bool = False) -> Dict[str, Any]:
        """带缓存 / 额度守卫的工具调用。

        返回 ``{"ok": bool, "data": ..., "credits": float, "cached": bool,
        "skipped": str, "error": str}``。
        """
        self._ensure()
        phash = _params_hash(tool, args)
        if not force:
            hit = self._cache_get(tool, phash)
            if hit is not None:
                self.cache_hits += 1
                self.credits_cached += hit["credits"]
                return {"ok": True, "data": hit["data"], "credits": 0.0,
                        "cached": True, "cached_credits": hit["credits"]}
        est = estimate_cost(tool, args)
        reason = self._guard(tool, est)
        if reason:
            self.skipped.append({"tool": tool, "reason": reason, "estimate": est})
            return {"ok": False, "skipped": reason, "credits": 0.0}
        full_args = dict(args)
        full_args.setdefault("user_task", self.user_task)
        full_args.setdefault("intent_summary", self.intent_summary)
        try:
            res = self._raw_call(tool, full_args)
        except Exception as exc:  # noqa: BLE001
            self.errors.append(f"{tool}: {exc}")
            self._record_usage(tool, 0, len(args.get("keywords") or args.get("asins") or []) or 1,
                               False, str(exc), args)
            return {"ok": False, "error": str(exc), "credits": 0.0}
        credits = float(res.get("credits") or 0)
        items = len(args.get("keywords") or args.get("asins") or []) or 1
        if not res.get("ok"):
            self.errors.append(f"{tool}: {res.get('error')}")
            self._record_usage(tool, credits, items, False, str(res.get("error") or ""), args)
            return {"ok": False, "error": res.get("error") or "调用失败", "credits": credits}
        self.calls += 1
        self.spent_run += credits
        self._record_usage(tool, credits, items, True, "", args)
        self._cache_put(tool, phash, args, res.get("data"), credits)
        return {"ok": True, "data": res.get("data"), "credits": credits, "cached": False}

    # ---- 业务封装 ----
    def quota_remote(self) -> Dict[str, Any]:
        """免费查询西柚账户额度（带 10 分钟缓存）。"""
        self._ensure()
        phash = _params_hash("get_account_credit_quota", {})
        hit = self._cache_get("get_account_credit_quota", phash)
        if hit is not None:
            return {"ok": True, "data": hit["data"], "cached": True}
        try:
            res = self._raw_call("get_account_credit_quota", {
                "user_task": self.user_task, "intent_summary": "查询剩余额度，避免超出周/月限制",
            })
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        if res.get("ok"):
            # 免费工具不进 usage 表，但缓存 10 分钟（用 expires_at 控制）
            data = res.get("data") or {}
            try:
                now = _now()
                self.conn.execute(
                    "INSERT INTO xiyou_cache (tool, params_hash, params_json, result_json, credits, created_at, expires_at) "
                    "VALUES (?,?,?,?,?,?,?) ON CONFLICT(tool, params_hash) DO UPDATE SET "
                    "result_json=excluded.result_json, created_at=excluded.created_at, expires_at=excluded.expires_at",
                    ("get_account_credit_quota", phash, "{}", json.dumps(data, ensure_ascii=False), 0.0,
                     now.isoformat(timespec="seconds"),
                     (now + datetime.timedelta(minutes=10)).isoformat(timespec="seconds")),
                )
                self.conn.commit()
            except Exception:  # noqa: BLE001
                pass
            return {"ok": True, "data": data, "cached": False}
        return {"ok": False, "error": res.get("error") or "查询额度失败"}

    def translate(self, keywords: Iterable[str], batch: int = 100) -> Dict[str, str]:
        """批量翻译，返回 ``{keyword: 中文译文}``；失败/无译文不出现在结果里。"""
        words = [str(k or "").strip() for k in keywords if str(k or "").strip()]
        seen: List[str] = []
        for w in words:
            if w not in seen:
                seen.append(w)
        out: Dict[str, str] = {}
        for i in range(0, len(seen), batch):
            chunk = seen[i:i + batch]
            res = self.call("translate_keywords", {"keywords": chunk})
            if not res.get("ok"):
                continue
            for item in ((res.get("data") or {}).get("items") or []):
                kw = str(item.get("keyword") or "")
                zh = str(item.get("translationZh") or "").strip()
                if kw and zh:
                    out[kw] = zh
        return out

    def keyword_info(self, keywords: Iterable[str], country: str = "JP", batch: int = 100) -> Dict[str, Dict[str, Any]]:
        """批量关键词基础指标，返回 ``{keyword: info}``。"""
        words = [str(k or "").strip() for k in keywords if str(k or "").strip()]
        seen: List[str] = []
        for w in words:
            if w not in seen:
                seen.append(w)
        out: Dict[str, Dict[str, Any]] = {}
        for i in range(0, len(seen), batch):
            chunk = seen[i:i + batch]
            res = self.call("get_keyword_info", {"keywords": chunk, "country": country})
            if not res.get("ok"):
                continue
            for item in ((res.get("data") or {}).get("list") or []):
                kw = str(item.get("searchTerm") or "").strip()
                if kw:
                    out[kw.lower()] = item
        return out

    def keyword_asin_analysis(self, keyword: str, country: str = "JP", page_size: int = 5) -> Dict[str, Any]:
        """关键词反查 ASIN（近 7 天）。"""
        res = self.call("get_keyword_asin_analysis", {
            "keyword": keyword, "country": country, "page": 1, "page_size": page_size,
        })
        if not res.get("ok"):
            return {"ok": False, "error": res.get("skipped") or res.get("error") or "", "items": []}
        data = res.get("data") or {}
        return {"ok": True, "items": data.get("list") or [], "total": int(data.get("total") or 0),
                "credits": res.get("credits") or 0, "cached": bool(res.get("cached"))}

    def asin_info(self, asins: Iterable[str], country: str = "JP") -> Dict[str, Dict[str, Any]]:
        """批量 ASIN 信息，返回 ``{ASIN: entity}``。"""
        codes = [str(a or "").strip().upper() for a in asins if str(a or "").strip()]
        seen: List[str] = []
        for a in codes:
            if a not in seen:
                seen.append(a)
        out: Dict[str, Dict[str, Any]] = {}
        for i in range(0, len(seen), 100):
            chunk = seen[i:i + 100]
            res = self.call("get_asin_info", {"asins": chunk, "country": country})
            if not res.get("ok"):
                continue
            for ent in ((res.get("data") or {}).get("entities") or []):
                code = str(ent.get("asin") or "").strip().upper()
                if code:
                    out[code] = ent
        return out

    def stats(self) -> Dict[str, Any]:
        return {
            "calls": self.calls,
            "cache_hits": self.cache_hits,
            "credits_spent": round(self.spent_run, 2),
            "credits_cached": round(self.credits_cached, 2),
            "run_budget": self.run_budget,
            "skipped": list(self.skipped),
            "errors": list(self.errors),
            "usage": usage_summary(self.conn),
        }


def get_client(conn: Any = None, run_budget: float = DEFAULT_RUN_BUDGET, **kwargs: Any) -> XiyouClient:
    """进程内共享一个客户端（复用 MCP 连接与初始化）。"""
    key = f"{id(conn) if conn is not None else 'default'}|{run_budget}"
    with _LOCK:
        cli = _CLIENT_CACHE.get(key)
        if cli is None:
            cli = XiyouClient(conn=conn, run_budget=run_budget, **kwargs)
            _CLIENT_CACHE[key] = cli
        else:
            cli.run_budget = float(run_budget or DEFAULT_RUN_BUDGET)
            cli.spent_run = 0.0
            cli.calls = 0
            cli.cache_hits = 0
            cli.credits_cached = 0.0
            cli.skipped = []
            cli.errors = []
            cli.run_id = f"{int(_now().timestamp())}"
        return cli
