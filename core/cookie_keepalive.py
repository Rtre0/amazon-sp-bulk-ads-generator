"""多账号登录态巡检（v2.27）。

解决什么问题
------------
赛狐的 Cookie 约 5 天过期，而且服务端**不回传 ``Set-Cookie``**（实测响应头
只有 ``Date``），所以没有任何「刷新令牌」可以续期。这个模块能做的不是
「让 Cookie 永不过期」，而是两件更有用的事：

1. **不让登录态在你不知情时失效** —— 每 30 分钟用每个账号的 Cookie 打一次
   0.2 秒的轻量接口，失效立刻标记出来。否则接口返回 ``code=2001`` 但 HTTP
   仍是 200，数据会变成「看着正常的假数据」（出单量全 0、广告全显示未开启）。
2. **用真实数据回答「定期访问能不能续期」** —— 每次探测结果都记下来，
   连续正常的天数会累计（``ok_streak`` / ``first_ok_at``）。跑过 5 天还活着，
   就说明服务端是滑动过期、巡检确实在保活；到 5 天准时挂，就说明是固定过期，
   只能重新登录。

并发模型
--------
每个账号一个线程并行探测（4 个账号总耗时约等于单个，不是 4 倍）。账号隔离
靠 :func:`core.sellfox_client.use_account` 的 ContextVar —— 每个线程各自设置，
不会串号。
"""

from __future__ import annotations

import datetime
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

from core import sellfox_client as sf
from core import app_log

#: 默认巡检间隔（分钟）。30 分钟一次，单次成本约 0.2 秒，一天 48 次可忽略。
DEFAULT_INTERVAL_MIN = 30
#: 下限 5 分钟 —— 再密就是在打赛狐接口，没必要且有被限流的风险。
MIN_INTERVAL_MIN = 5
MAX_INTERVAL_MIN = 24 * 60
#: 并行探测的线程上限（账号再多也不会同时开一堆连接）。
PROBE_WORKERS = 8
#: 启动后延迟多少秒做第一次巡检，避开应用冷启动。
FIRST_RUN_DELAY_SEC = 5

_lock = threading.RLock()
_thread: Optional[threading.Thread] = None
_stop = threading.Event()
_interval_min = DEFAULT_INTERVAL_MIN
_last_run = ""
_next_run = ""
_last_results: List[Dict[str, Any]] = []


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _add_minutes(iso: str, minutes: int) -> str:
    try:
        base = datetime.datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        base = datetime.datetime.now()
    return (base + datetime.timedelta(minutes=minutes)).isoformat(timespec="seconds")


def clamp_interval(minutes: Any) -> int:
    """把间隔夹到 [5, 1440] 分钟；非法值退回默认 30。"""
    try:
        val = int(minutes)
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_MIN
    return max(MIN_INTERVAL_MIN, min(MAX_INTERVAL_MIN, val))


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------
def probe_account(account_id: str, timeout: int = 15) -> Dict[str, Any]:
    """探测单个账号的登录态（在它自己的 Cookie 上下文里）。"""
    acc = sf.get_account(account_id)
    if not acc:
        return {
            "account_id": account_id,
            "label": "",
            "alive": None,
            "code": -1,
            "msg": "账号不存在",
            "latency_ms": 0,
        }
    with sf.use_account(account_id):
        result = sf.probe_login(timeout=timeout)
    return {
        "account_id": account_id,
        "label": acc.get("label") or "未命名账号",
        **result,
    }


def probe_all(
    account_ids: Optional[List[str]] = None,
    timeout: int = 15,
) -> List[Dict[str, Any]]:
    """并行探测多个账号。``account_ids`` 为空表示全部账号。"""
    accounts = sf.list_accounts()
    ids = [a.get("id") for a in accounts if a.get("id")]
    if account_ids:
        wanted = {str(i) for i in account_ids}
        ids = [i for i in ids if i in wanted]
    if not ids:
        return []

    results: List[Dict[str, Any]] = []
    workers = min(PROBE_WORKERS, len(ids))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ka-probe") as pool:
        futures = {pool.submit(probe_account, aid, timeout): aid for aid in ids}
        for fut in as_completed(futures):
            aid = futures[fut]
            try:
                results.append(fut.result())
            except Exception as exc:  # noqa: BLE001
                results.append({
                    "account_id": aid,
                    "label": "",
                    "alive": None,
                    "code": -1,
                    "msg": f"探测异常：{exc}"[:200],
                    "latency_ms": 0,
                })
    results.sort(key=lambda r: r.get("account_id") or "")
    return results


def run_once(
    account_ids: Optional[List[str]] = None,
    timeout: int = 15,
) -> Dict[str, Any]:
    """巡检一轮并把结果写回账号池。返回汇总（含每账号明细）。"""
    global _last_run, _last_results, _next_run

    started = time.time()
    results = probe_all(account_ids, timeout)
    now = _now()

    newly_expired = []
    recovered = []
    for r in results:
        prev_alive = None
        try:
            acc = sf.get_account(r["account_id"]) or {}
            prev_alive = (acc.get("keepalive") or {}).get("alive")
        except Exception:  # noqa: BLE001
            pass
        if prev_alive is not False and r.get("alive") is False:
            newly_expired.append(r)
        elif prev_alive is False and r.get("alive") is True:
            recovered.append(r)
        try:
            sf.update_account_keepalive(r["account_id"], {
                "at": now,
                "alive": r.get("alive"),
                "code": r.get("code"),
                "msg": r.get("msg"),
                "latency_ms": r.get("latency_ms"),
            })
        except Exception:  # noqa: BLE001 —— 单个账号写失败不能中断整轮
            pass

    with _lock:
        _last_run = now
        _last_results = results
        if _thread is not None and _thread.is_alive():
            _next_run = _add_minutes(now, _interval_min)

    expired = [r for r in results if r.get("alive") is False]
    try:
        snap = app_log.rate_snapshot()
        app_log.log(
            "INFO", "keepalive",
            f"巡检一轮 账号={len(results)} 正常={sum(1 for r in results if r.get('alive') is True)} "
            f"失效={len(expired)} 未知={sum(1 for r in results if r.get('alive') is None)} "
            f"耗时={int((time.time() - started) * 1000)}ms",
        )
        for r in newly_expired:
            app_log.audit(
                "巡检发现登录态失效", account_id=r["account_id"],
                target=r.get("label") or "", result="fail",
                message=f"code={r.get('code')} {r.get('msg') or ''}".strip(),
                detail={"code": r.get("code"), "msg": r.get("msg"),
                        "last_60s": snap.get("last_60s", 0),
                        "peak_inflight": snap.get("peak_inflight", 0)},
                source="keepalive",
            )
        for r in recovered:
            app_log.audit(
                "登录态已恢复", account_id=r["account_id"],
                target=r.get("label") or "", result="ok",
                message="巡检恢复正常", source="keepalive",
            )
    except Exception:  # noqa: BLE001
        pass
    return {
        "ok": True,
        "at": now,
        "elapsed_ms": int((time.time() - started) * 1000),
        "total": len(results),
        "alive": sum(1 for r in results if r.get("alive") is True),
        "expired": len(expired),
        "unknown": sum(1 for r in results if r.get("alive") is None),
        "expired_accounts": [
            {"id": r["account_id"], "label": r.get("label"), "msg": r.get("msg")}
            for r in expired
        ],
        "results": results,
    }


# ---------------------------------------------------------------------------
# 定时循环
# ---------------------------------------------------------------------------
def _loop() -> None:
    global _next_run
    if _stop.wait(FIRST_RUN_DELAY_SEC):
        return
    while True:
        try:
            run_once()
        except Exception:  # noqa: BLE001 —— 循环不能因为一轮失败就退出
            pass
        with _lock:
            _next_run = _add_minutes(_now(), _interval_min)
        if _stop.wait(_interval_min * 60):
            return


def start(interval_minutes: Any = DEFAULT_INTERVAL_MIN) -> Dict[str, Any]:
    """开启巡检（幂等：已在跑就只更新间隔）。"""
    global _thread, _interval_min, _next_run
    with _lock:
        _interval_min = clamp_interval(interval_minutes)
        if _thread is not None and _thread.is_alive():
            _next_run = _add_minutes(_now(), _interval_min)
            return status()
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="cookie-keepalive", daemon=True)
        _thread.start()
        _next_run = _add_minutes(_now(), _interval_min)
    return status()


def stop() -> Dict[str, Any]:
    """停止巡检（不等待正在跑的探测）。"""
    global _thread, _next_run
    _stop.set()
    with _lock:
        _thread = None
        _next_run = ""
    return status()


def is_running() -> bool:
    with _lock:
        return _thread is not None and _thread.is_alive()


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------
def _survival(acc: Dict[str, Any]) -> Dict[str, Any]:
    """把一个账号的巡检记录换算成「连续正常多久」这种能看懂的说法。"""
    ka = acc.get("keepalive") or {}
    first_ok = ka.get("first_ok_at") or ""
    hours = 0.0
    if first_ok and ka.get("alive"):
        try:
            began = datetime.datetime.fromisoformat(first_ok)
            hours = (datetime.datetime.now() - began).total_seconds() / 3600
        except (ValueError, TypeError):
            hours = 0.0
    return {
        "alive": ka.get("alive"),
        "last_at": ka.get("last_at") or "",
        "code": ka.get("code"),
        "msg": ka.get("msg") or "",
        "latency_ms": ka.get("latency_ms") or 0,
        "ok_streak": ka.get("ok_streak") or 0,
        "first_ok_at": first_ok,
        "alive_hours": round(hours, 1),
        "history": ka.get("history") or [],
    }


def status() -> Dict[str, Any]:
    """给前端的状态快照。"""
    accounts = []
    for acc in sf.list_accounts():
        accounts.append({
            "id": acc.get("id"),
            "label": acc.get("label"),
            "shop_count": acc.get("shop_count") or 0,
            "active": acc.get("active"),
            "survival": _survival(acc),
        })

    expired = [a for a in accounts if (a["survival"].get("alive") is False)]
    with _lock:
        return {
            "enabled": is_running(),
            "interval_minutes": _interval_min,
            "last_run": _last_run,
            "next_run": _next_run,
            "expired_count": len(expired),
            "expired": [{"id": a["id"], "label": a["label"]} for a in expired],
            "accounts": accounts,
            "last_results": _last_results,
            "limits": {"min": MIN_INTERVAL_MIN, "max": MAX_INTERVAL_MIN,
                       "default": DEFAULT_INTERVAL_MIN},
        }


def configure(
    interval_minutes: Any = None,
    enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    """改配置：``enabled=True/False`` 开关巡检，``interval_minutes`` 改间隔。"""
    global _interval_min
    if interval_minutes is not None:
        _interval_min = clamp_interval(interval_minutes)
    if enabled is True:
        return start(_interval_min)
    if enabled is False:
        return stop()
    if interval_minutes is not None and is_running():
        # 间隔变了要让循环用新值：停掉再起
        stop()
        return start(_interval_min)
    return status()
