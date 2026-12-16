# -*- coding: utf-8 -*-
"""本地运行日志与操作审计（v2.29）。

分两层，各管各的：

1. **运行日志**（文件）：按天写到数据目录 ``logs/app-YYYY-MM-DD.log``，
   记录启动/关闭、慢请求、接口异常、外部 ERP 接口调用与登录态失效事件，
   默认保留 14 天。给排查「程序哪里出错 / 为什么登录态掉了」用。
2. **操作审计**（SQLite ``operation_log`` 表）：记录写操作、账号/Cookie 变更、
   巡检失效与恢复等业务事件，默认保留 90 天。给「谁在什么时候做了什么」用。

另外在内存里滚动统计外部 ERP 接口的请求速率（近 10 秒 / 60 秒 / 5 分钟请求数、
当前并发、并发峰值、登录态失效次数与当时的前置请求量）。登录态失效时把
「失效前 60 秒打了多少请求、并发峰值多少」一起记下来，直接回答
「是不是请求太多太快把 Cookie 打掉了」。

安全约束：绝不记录 Cookie 值、密码、令牌或完整响应体；错误信息截断到 200 字。
"""
from __future__ import annotations

import collections
import datetime
import json
import logging
import os
import re
import threading
import time
import traceback
import urllib.parse
from typing import Any, Dict, List, Optional

from core import database as db
from core.paths import DATA_DIR

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
LOG_DIR = os.path.join(DATA_DIR, "logs")
LOG_RETENTION_DAYS = 14
AUDIT_RETENTION_DAYS = 90
MAX_LOG_BYTES = 20 * 1024 * 1024      # 单文件 20MB 后切 .1 / .2 …
SLOW_REQUEST_MS = 3000
_LOG_NAME_RE = re.compile(r"^app-\d{4}-\d{2}-\d{2}(\.\d+)?\.log$")
_RECENT_CAP = 5000

_write_lock = threading.RLock()
_last_log_cleanup = 0.0
_last_audit_cleanup = 0.0

# ---------------------------------------------------------------------------
# 运行日志（文件）
# ---------------------------------------------------------------------------
def _now_ts() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _now_ts_ms() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def ensure_log_dir() -> None:
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
    except OSError:
        pass


def _clean_str(s: Any, limit: int = 4000) -> str:
    txt = str(s if s is not None else "")
    txt = txt.replace("\r", " ").replace("\n", " | ")
    return txt[:limit]


def _cleanup_old_logs(force: bool = False) -> None:
    """删掉超过保留天数的日志文件（每小时最多检查一次）。"""
    global _last_log_cleanup
    now = time.time()
    if not force and now - _last_log_cleanup < 3600:
        return
    _last_log_cleanup = now
    if not os.path.isdir(LOG_DIR):
        return
    cutoff = now - LOG_RETENTION_DAYS * 86400
    try:
        for name in os.listdir(LOG_DIR):
            if not _LOG_NAME_RE.match(name):
                continue
            p = os.path.join(LOG_DIR, name)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
            except OSError:
                pass
    except OSError:
        pass


def cleanup_old_logs(force: bool = False) -> None:
    """公开入口：清理超过保留天数的日志文件。"""
    _cleanup_old_logs(force=force)


def _current_log_path() -> str:
    day = datetime.datetime.now().strftime("%Y-%m-%d")
    base = f"app-{day}.log"
    p = os.path.join(LOG_DIR, base)
    if not os.path.exists(p) or os.path.getsize(p) < MAX_LOG_BYTES:
        return p
    for idx in range(1, 50):
        alt = os.path.join(LOG_DIR, f"app-{day}.{idx}.log")
        if not os.path.exists(alt) or os.path.getsize(alt) < MAX_LOG_BYTES:
            return alt
    return p


def write_line(level: str, module: str, message: Any) -> None:
    """写一行运行日志；任何异常都吞掉，日志不能拖垮业务。"""
    try:
        ensure_log_dir()
        _cleanup_old_logs()
        line = (
            f"{_now_ts_ms()} [{str(level or 'INFO').upper()}] "
            f"[{_clean_str(module, 40)}] {_clean_str(message)}"
        )
        with _write_lock:
            p = _current_log_path()
            with open(p, "a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def log(level: str, module: str, message: Any) -> None:
    write_line(level, module, message)


def log_exception(module: str, message: Any, exc: Optional[BaseException] = None) -> None:
    """把异常与堆栈写入运行日志（单行，便于 tail/grep）。"""
    try:
        if exc is not None:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        else:
            tb = traceback.format_exc()
        write_line("ERROR", module, f"{_clean_str(message, 300)} :: {_clean_str(tb, 3000)}")
    except Exception:  # noqa: BLE001
        pass


class _FileLogHandler(logging.Handler):
    """把标准库 logging（定时任务等）的输出接到运行日志文件。"""

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - 薄封装
        try:
            write_line(record.levelname, record.name, self.format(record))
        except Exception:  # noqa: BLE001
            pass


def setup_logging() -> None:
    """把根 logger / 定时任务 logger 接到文件；重复调用不会重复加 handler。"""
    try:
        ensure_log_dir()
        _cleanup_old_logs(force=True)
        root = logging.getLogger()
        if not any(getattr(h, "_app_log_handler", False) for h in root.handlers):
            h = _FileLogHandler()
            h._app_log_handler = True  # type: ignore[attr-defined]
            h.setLevel(logging.INFO)
            h.setFormatter(logging.Formatter("%(message)s"))
            root.addHandler(h)
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)
        sched = logging.getLogger("core.scheduler")
        if sched.level == logging.NOTSET or sched.level > logging.INFO:
            sched.setLevel(logging.INFO)
        # uvicorn.error 默认 propagate=False，单独挂一份
        uverr = logging.getLogger("uvicorn.error")
        if not any(getattr(h, "_app_log_handler", False) for h in uverr.handlers):
            h2 = _FileLogHandler()
            h2._app_log_handler = True  # type: ignore[attr-defined]
            h2.setLevel(logging.INFO)
            uverr.addHandler(h2)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 外部 ERP 接口调用统计（内存滚动窗口 + 写入文件日志）
# ---------------------------------------------------------------------------
_erp_lock = threading.RLock()
_erp_inflight = 0
_erp_peak_inflight = 0
_erp_recent: collections.deque = collections.deque(maxlen=_RECENT_CAP)
_erp_second: Dict[int, int] = {}
_erp_minute: Dict[str, int] = {}
_erp_day = {"date": "", "count": 0}
_auth_events: collections.deque = collections.deque(maxlen=200)
_auth_fail_total = 0
_last_auth_audit: Dict[str, float] = {}


def _short_endpoint(endpoint: Any) -> str:
    txt = str(endpoint or "").split("?")[0]
    txt = re.sub(r"^https?://[^/]+", "", txt)
    return txt.strip("/")[:120] or "-"


def erp_begin() -> int:
    """外部 ERP 请求开始：返回当前在途并发数。"""
    global _erp_inflight, _erp_peak_inflight
    with _erp_lock:
        _erp_inflight += 1
        if _erp_inflight > _erp_peak_inflight:
            _erp_peak_inflight = _erp_inflight
        return _erp_inflight


def _prune_buckets(now: float) -> None:
    sec_cut = int(now) - 900
    for k in [k for k in _erp_second if k < sec_cut]:
        _erp_second.pop(k, None)
    min_cut = datetime.datetime.fromtimestamp(now - 3 * 3600).strftime("%Y-%m-%d %H:%M")
    for k in [k for k in _erp_minute if k < min_cut]:
        _erp_minute.pop(k, None)


def rate_snapshot() -> Dict[str, Any]:
    """当前请求速率快照（用于登录态失效时留证）。"""
    with _erp_lock:
        now = time.time()
        _prune_buckets(now)
        last10 = sum(v for k, v in _erp_second.items() if k >= int(now) - 10)
        last60 = sum(v for k, v in _erp_second.items() if k >= int(now) - 60)
        last300 = sum(v for k, v in _erp_second.items() if k >= int(now) - 300)
        today = datetime.datetime.now().strftime("%Y-%m-%d")
        return {
            "last_10s": last10,
            "last_60s": last60,
            "last_300s": last300,
            "current_inflight": _erp_inflight,
            "peak_inflight": _erp_peak_inflight,
            "calls_today": _erp_day["count"] if _erp_day["date"] == today else 0,
            "auth_fail_total": _auth_fail_total,
        }


def erp_end(
    endpoint: str,
    *,
    account_id: str = "",
    method: str = "POST",
    http_status: Optional[int] = None,
    code: Any = None,
    ok: bool = True,
    auth_fail: bool = False,
    latency_ms: int = 0,
    error: str = "",
    inflight: int = 0,
) -> None:
    """外部 ERP 请求结束：更新滚动统计、写日志；登录失效时额外留证。"""
    global _erp_inflight, _auth_fail_total
    ep = _short_endpoint(endpoint)
    now = time.time()
    now_iso = _now_ts()
    err_txt = _clean_str(error, 200)
    record: Dict[str, Any] = {
        "at": now_iso,
        "ts": round(now, 3),
        "account_id": str(account_id or ""),
        "endpoint": ep,
        "method": method,
        "ok": bool(ok),
        "code": code,
        "auth_fail": bool(auth_fail),
        "latency_ms": int(latency_ms or 0),
        "inflight": int(inflight or 0),
        "error": err_txt,
    }
    need_auth_audit = False
    auth_event: Dict[str, Any] = {}
    snap: Dict[str, Any] = {}
    with _erp_lock:
        if _erp_inflight > 0:
            _erp_inflight -= 1
        record["inflight_after"] = _erp_inflight
        _erp_recent.append(record)
        _prune_buckets(now)
        sec = int(now)
        _erp_second[sec] = _erp_second.get(sec, 0) + 1
        mkey = datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M")
        _erp_minute[mkey] = _erp_minute.get(mkey, 0) + 1
        today = datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        if _erp_day["date"] != today:
            _erp_day["date"] = today
            _erp_day["count"] = 0
        _erp_day["count"] += 1
        if auth_fail:
            _auth_fail_total += 1
            snap = {
                "last_10s": sum(v for k, v in _erp_second.items() if k >= sec - 10),
                "last_60s": sum(v for k, v in _erp_second.items() if k >= sec - 60),
                "last_300s": sum(v for k, v in _erp_second.items() if k >= sec - 300),
                "peak_inflight": _erp_peak_inflight,
                "current_inflight": _erp_inflight,
            }
            auth_event = {
                "at": now_iso,
                "account_id": str(account_id or ""),
                "endpoint": ep,
                "code": code,
                "message": err_txt,
                **snap,
            }
            _auth_events.append(auth_event)
            key = str(account_id or "-")
            if now - _last_auth_audit.get(key, 0) >= 60:
                _last_auth_audit[key] = now
                need_auth_audit = True

    if auth_fail:
        write_line(
            "ERROR", "erp",
            f"登录态失效 {method} {ep} account={account_id or '-'} code={code} "
            f"近60秒请求={snap.get('last_60s', 0)} 并发峰值={snap.get('peak_inflight', 0)} "
            f"耗时={record['latency_ms']}ms {err_txt}",
        )
    elif not ok:
        write_line(
            "WARNING", "erp",
            f"{method} {ep} account={account_id or '-'} 失败 code={code} "
            f"http={http_status if http_status is not None else '-'} "
            f"耗时={record['latency_ms']}ms {err_txt}",
        )
    else:
        write_line(
            "INFO", "erp",
            f"{method} {ep} account={account_id or '-'} ok code={code if code is not None else '-'} "
            f"耗时={record['latency_ms']}ms 并发={record['inflight']}",
        )

    if need_auth_audit:
        audit(
            "登录态失效",
            account_id=account_id,
            target=ep,
            result="fail",
            message=f"code={code} {err_txt}".strip(),
            detail={
                "endpoint": ep,
                "method": method,
                "code": code,
                "last_10s": snap.get("last_10s", 0),
                "last_60s": snap.get("last_60s", 0),
                "last_300s": snap.get("last_300s", 0),
                "peak_inflight": snap.get("peak_inflight", 0),
            },
            source="erp",
        )


def recent_erp_calls(limit: int = 100) -> List[Dict[str, Any]]:
    with _erp_lock:
        items = list(_erp_recent)
    return list(reversed(items))[: max(1, min(int(limit or 100), 1000))]


def erp_stats(minutes: int = 60, limit: int = 100) -> Dict[str, Any]:
    """给前端诊断页用的请求统计（近 N 分钟按分钟计数 + 最近调用 + 失效事件）。"""
    minutes = max(1, min(int(minutes or 60), 720))
    limit = max(1, min(int(limit or 100), 500))
    with _erp_lock:
        now = time.time()
        _prune_buckets(now)
        last10 = sum(v for k, v in _erp_second.items() if k >= int(now) - 10)
        last60 = sum(v for k, v in _erp_second.items() if k >= int(now) - 60)
        last300 = sum(v for k, v in _erp_second.items() if k >= int(now) - 300)
        today = datetime.datetime.now().strftime("%Y-%m-%d")
        per_minute: List[Dict[str, Any]] = []
        base = datetime.datetime.now().replace(second=0, microsecond=0)
        for i in range(minutes - 1, -1, -1):
            m = base - datetime.timedelta(minutes=i)
            key = m.strftime("%Y-%m-%d %H:%M")
            per_minute.append({"minute": m.strftime("%H:%M"), "count": int(_erp_minute.get(key, 0))})
        recent_calls = list(reversed(list(_erp_recent)))[:limit]
        auth_events = list(reversed(list(_auth_events)))[:50]
        return {
            "ok": True,
            "server_time": _now_ts(),
            "today_total": _erp_day["count"] if _erp_day["date"] == today else 0,
            "last_10s": last10,
            "last_1m": last60,
            "last_5m": last300,
            "current_inflight": _erp_inflight,
            "peak_inflight": _erp_peak_inflight,
            "auth_fail_total": _auth_fail_total,
            "per_minute": per_minute,
            "recent_auth_events": auth_events,
            "recent_calls": recent_calls,
        }


def reset_erp_stats() -> None:
    """测试用：清空内存统计。"""
    global _erp_inflight, _erp_peak_inflight, _auth_fail_total
    with _erp_lock:
        _erp_inflight = 0
        _erp_peak_inflight = 0
        _erp_recent.clear()
        _erp_second.clear()
        _erp_minute.clear()
        _erp_day["date"] = ""
        _erp_day["count"] = 0
        _auth_events.clear()
        _auth_fail_total = 0
        _last_auth_audit.clear()


# ---------------------------------------------------------------------------
# 操作审计（SQLite）
# ---------------------------------------------------------------------------
_schema_lock = threading.Lock()
_schema_ready = False

_ACTION_LABELS = {
    "/api/analyze": "解析上传表格",
    "/api/generate": "生成 Bulk 表",
    "/api/auto-ads/create-via-api": "创建自动广告",
    "/api/manual-ads/create-via-api": "创建手动广告",
    "/api/manual-ads/export-bulk": "导出手动 Bulk",
    "/api/sync/products": "同步商品",
    "/api/sync/search-terms": "同步搜索词",
    "/api/sync/search-terms/range": "区间同步搜索词",
    "/api/sync/all-accounts": "全账号同步",
    "/api/cookie/update": "更新 Cookie",
    "/api/cookie/grab": "抓取 Cookie",
    "/api/cookie/keepalive/run": "立即巡检登录态",
    "/api/cookie/keepalive/config": "修改巡检设置",
    "/api/accounts/login": "账号登录",
    "/api/accounts/login/cancel": "取消登录",
    "/api/accounts": "账号管理",
    "/api/product-board/pause-ads": "暂停/开启广告",
    "/api/product-board/copy-ads": "复制广告",
    "/api/product-board/cost": "修改商品成本",
    "/api/product-board/export": "导出产品总览",
    "/api/auto-ads/move-to-portfolio": "移动广告到组合",
    "/api/portfolio-rename/apply": "批量改名",
    "/api/ad-copy/preview": "拉取出单广告",
    "/api/ad-copy/copy": "出单复制广告",
    "/api/ad-copy/create-auto-ad": "一键开自动广告",
    "/api/category-ads/sync-sales": "更新出单数据",
    "/api/category-ads/suggest": "拉取建议类目",
    "/api/category-ads/create": "创建类目广告",
    "/api/category-ads/export-bulk": "导出类目 Bulk",
    "/api/category-ads/refresh-ads": "刷新广告状态",
    "/api/shop-daily/sync": "同步店铺日报",
    "/api/finance/sync": "同步财务数据",
    "/api/finance/v2/sync/month": "同步月度利润",
    "/api/finance/v2/sync/settlements": "同步结算单",
    "/api/scheduler/config": "修改定时任务",
    "/api/scheduler/run-now": "手动执行定时任务",
    "/api/dictionary/import": "导入词库",
    "/api/dictionary": "编辑词库",
    "/api/dictionary/rematch": "词库重新匹配",
    "/api/product-categories": "编辑品类库",
    "/api/shops/register": "注册店铺",
    "/api/shops/discover": "发现店铺",
    "/api/shops/{id}/alias": "修改店铺备注",
}


def action_label(path: str) -> str:
    """把接口路径翻译成中文动作名；未知路径原样返回。"""
    p = str(path or "").split("?")[0].rstrip("/") or "/"
    if p in _ACTION_LABELS:
        return _ACTION_LABELS[p]
    for prefix, label in _ACTION_LABELS.items():
        if "{" in prefix:
            head = prefix.split("{")[0].rstrip("/")
            if head and p.startswith(head + "/"):
                return label
    if p.startswith("/api/accounts"):
        return "账号管理"
    if p.startswith("/api/shops/"):
        return "修改店铺"
    if p.startswith("/api/dictionary"):
        return "词库操作"
    if p.startswith("/api/finance"):
        return "财务操作"
    if p.startswith("/api/category-ads"):
        return "类目投放操作"
    if p.startswith("/api/sync"):
        return "同步数据"
    if p.startswith("/api/scheduler"):
        return "定时任务"
    return p


def ensure_schema() -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        conn = db.get_conn()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS operation_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at  TEXT NOT NULL,
                action      TEXT NOT NULL,
                shop_id     TEXT NOT NULL DEFAULT '',
                account_id  TEXT NOT NULL DEFAULT '',
                target      TEXT NOT NULL DEFAULT '',
                result      TEXT NOT NULL DEFAULT 'ok',
                message     TEXT NOT NULL DEFAULT '',
                detail      TEXT NOT NULL DEFAULT '',
                batch_id    TEXT NOT NULL DEFAULT '',
                elapsed_ms  INTEGER NOT NULL DEFAULT 0,
                source      TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_oplog_created
                ON operation_log(created_at);
            CREATE INDEX IF NOT EXISTS idx_oplog_shop
                ON operation_log(shop_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_oplog_action
                ON operation_log(action, created_at);
            """
        )
        conn.commit()
        _schema_ready = True


def cleanup_audits(days: int = AUDIT_RETENTION_DAYS, force: bool = False) -> int:
    """删除超过保留天数的审计记录（每小时最多执行一次）。"""
    global _last_audit_cleanup
    now = time.time()
    if not force and now - _last_audit_cleanup < 3600:
        return 0
    _last_audit_cleanup = now
    try:
        ensure_schema()
        cutoff = (
            datetime.datetime.now() - datetime.timedelta(days=int(days))
        ).strftime("%Y-%m-%d %H:%M:%S")
        conn = db.get_conn()
        cur = conn.execute("DELETE FROM operation_log WHERE created_at < ?", (cutoff,))
        conn.commit()
        return int(cur.rowcount or 0)
    except Exception:  # noqa: BLE001
        return 0


def audit(
    action: str,
    *,
    shop_id: str = "",
    account_id: str = "",
    target: str = "",
    result: str = "ok",
    message: str = "",
    detail: Optional[Dict[str, Any]] = None,
    batch_id: str = "",
    elapsed_ms: int = 0,
    source: str = "manual",
) -> bool:
    """写一条操作审计；任何异常都吞掉，绝不能影响业务请求。"""
    try:
        ensure_schema()
        cleanup_audits()
        ts = _now_ts()
        detail_txt = ""
        if detail:
            try:
                detail_txt = json.dumps(detail, ensure_ascii=False, default=str)[:4000]
            except Exception:  # noqa: BLE001
                detail_txt = _clean_str(detail, 4000)
        conn = db.get_conn()
        conn.execute(
            "INSERT INTO operation_log "
            "(created_at, action, shop_id, account_id, target, result, message, "
            " detail, batch_id, elapsed_ms, source) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                ts, _clean_str(action, 80), str(shop_id or ""), str(account_id or ""),
                _clean_str(target, 200), str(result or "ok"), _clean_str(message, 500),
                detail_txt, str(batch_id or ""), int(elapsed_ms or 0), str(source or ""),
            ),
        )
        conn.commit()
        lvl = "INFO" if str(result or "ok") == "ok" else "WARNING"
        write_line(
            lvl, "audit",
            f"{action} shop={shop_id or '-'} account={account_id or '-'} "
            f"target={_clean_str(target, 120) or '-'} result={result} "
            f"耗时={int(elapsed_ms or 0)}ms {_clean_str(message, 300)}",
        )
        return True
    except Exception:  # noqa: BLE001
        return False


def list_audits(
    limit: int = 200,
    shop_id: str = "",
    action: str = "",
    result: str = "",
    keyword: str = "",
    start: str = "",
    end: str = "",
) -> List[Dict[str, Any]]:
    """按条件查操作审计（新的在前）。"""
    try:
        ensure_schema()
        limit = max(1, min(int(limit or 200), 1000))
        sql = "SELECT * FROM operation_log WHERE 1=1"
        args: List[Any] = []
        if shop_id:
            sql += " AND shop_id = ?"
            args.append(str(shop_id).strip())
        if action:
            sql += " AND action LIKE ?"
            args.append(f"%{str(action).strip()}%")
        if result:
            sql += " AND result = ?"
            args.append(str(result).strip())
        if keyword:
            sql += " AND (action LIKE ? OR message LIKE ? OR target LIKE ? OR detail LIKE ?)"
            kw = f"%{str(keyword).strip()}%"
            args.extend([kw, kw, kw, kw])
        if start:
            sql += " AND created_at >= ?"
            args.append(str(start).strip()[:10])
        if end:
            e = str(end).strip()
            if len(e) == 10:
                e += " 23:59:59"
            sql += " AND created_at <= ?"
            args.append(e)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        conn = db.get_conn()
        rows = conn.execute(sql, tuple(args)).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            if d.get("detail"):
                try:
                    d["detail_obj"] = json.loads(d["detail"])
                except Exception:  # noqa: BLE001
                    d["detail_obj"] = None
            out.append(d)
        return out
    except Exception:  # noqa: BLE001
        return []


def record_http(
    method: str,
    path: str,
    status_code: int,
    elapsed_ms: int,
    query: str = "",
) -> None:
    """HTTP 中间件调用：慢请求 / 5xx 写文件日志，写操作写审计。"""
    try:
        method = str(method or "GET").upper()
        path = str(path or "/")
        if not path.startswith("/api/"):
            return
        if path.startswith("/api/image-proxy") or path.startswith("/api/logs"):
            return
        elapsed_ms = int(elapsed_ms or 0)
        status_code = int(status_code or 0)
        if elapsed_ms >= SLOW_REQUEST_MS:
            write_line("WARNING", "api", f"慢请求 {method} {path} {status_code} {elapsed_ms}ms")
        if method in ("POST", "PUT", "DELETE", "PATCH"):
            shop_id = ""
            if query:
                try:
                    qs = urllib.parse.parse_qs(str(query))
                    shop_id = (qs.get("shop_id") or [""])[0]
                except Exception:  # noqa: BLE001
                    shop_id = ""
            result = "ok" if status_code < 400 else "fail"
            msg = f"HTTP {status_code} · {elapsed_ms}ms"
            if status_code >= 500:
                write_line("ERROR", "api", f"接口错误 {method} {path} {status_code} {elapsed_ms}ms")
            elif status_code >= 400:
                write_line("WARNING", "api", f"接口失败 {method} {path} {status_code} {elapsed_ms}ms")
            audit(
                action_label(path),
                shop_id=shop_id,
                result=result,
                message=msg,
                detail={"method": method, "path": path, "status": status_code},
                elapsed_ms=elapsed_ms,
                source="api",
            )
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 日志文件查询（给前端）
# ---------------------------------------------------------------------------
def log_file_path(name: str) -> str:
    """校验文件名并返回绝对路径；非法或不存在返回空串（防目录穿越）。"""
    safe = os.path.basename(str(name or "").strip())
    if not _LOG_NAME_RE.match(safe):
        return ""
    p = os.path.join(LOG_DIR, safe)
    return p if os.path.isfile(p) else ""


def list_log_files() -> List[Dict[str, Any]]:
    try:
        ensure_log_dir()
        _cleanup_old_logs()
        out: List[Dict[str, Any]] = []
        for name in os.listdir(LOG_DIR):
            if not _LOG_NAME_RE.match(name):
                continue
            p = os.path.join(LOG_DIR, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append({
                "name": name,
                "size": st.st_size,
                "size_kb": round(st.st_size / 1024.0, 1),
                "mtime": int(st.st_mtime),
                "updated_at": datetime.datetime.fromtimestamp(st.st_mtime).strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
            })
        out.sort(key=lambda x: (x["mtime"], x["name"]), reverse=True)
        return out
    except Exception:  # noqa: BLE001
        return []


def tail_log(name: str, lines: int = 300, level: str = "", keyword: str = "") -> Dict[str, Any]:
    """读取日志文件末尾若干行，可按级别与关键词过滤。"""
    p = log_file_path(name)
    if not p:
        return {"ok": False, "error": "日志文件不存在", "file": "", "lines": [], "total": 0}
    try:
        n = max(1, min(int(lines or 300), 2000))
        size = os.path.getsize(p)
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            if size > 4 * 1024 * 1024:
                f.seek(size - 4 * 1024 * 1024)
                f.readline()  # 丢掉半行
            raw_lines = f.read().splitlines()
        lv = str(level or "").strip().upper()
        kw = str(keyword or "").strip().lower()
        filtered = []
        for ln in raw_lines:
            if lv and f"[{lv}]" not in ln.upper():
                continue
            if kw and kw not in ln.lower():
                continue
            filtered.append(ln)
        return {
            "ok": True,
            "file": os.path.basename(p),
            "lines": filtered[-n:],
            "total": len(filtered),
            "file_lines": len(raw_lines),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"读取日志失败：{exc}", "file": "", "lines": [], "total": 0}
