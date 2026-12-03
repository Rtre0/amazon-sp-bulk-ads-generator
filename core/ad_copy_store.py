"""出单复制广告的本地快照（v2.23）。

为什么要落盘
------------
出单预览要读订单、活动、广告商品和两张报表，首轮约 20 秒。之前只在内存里
缓存 5 分钟，服务一重启、用户一换区间就全部重拉。这里把**已经算好的预览**
连同店铺全部活动名一起写进本地 SQLite：

* 同一店铺 + 同一时间范围再次打开，直接读本地，毫秒级返回；
* 用户点「同步赛狐状态」时才重新调用赛狐；
* 复制成功后把新活动写回快照，标记「刚刚创建，待同步确认」；
* 快照过期或赛狐读取失败时，仍能展示上一次结果，并明确标注不是最新。

只新增 ``ad_copy_snapshots`` 一张表，不动商品库、搜索词报表等现有表。
"""

from __future__ import annotations

import datetime
import json
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from core import database as db

#: 本地快照默认有效 6 小时。用户随时可以手动同步，避免每次打开都等接口。
DEFAULT_TTL_SECONDS = 6 * 3600

#: 超过 30 天的旧区间快照自动清理，避免长期查不同日期把数据库撑大。
RETENTION_DAYS = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS ad_copy_snapshots (
    account_id      TEXT NOT NULL DEFAULT '',
    shop_id         TEXT NOT NULL,
    start_date      TEXT NOT NULL,
    end_date        TEXT NOT NULL,
    synced_at       TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    preview_json    TEXT NOT NULL,
    campaigns_json  TEXT NOT NULL DEFAULT '[]',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (account_id, shop_id, start_date, end_date)
);
CREATE INDEX IF NOT EXISTS idx_ad_copy_snapshot_shop
    ON ad_copy_snapshots(shop_id, start_date, end_date);
"""


def _now(now: Optional[datetime.datetime] = None) -> datetime.datetime:
    return now or datetime.datetime.now()


def _iso(value: datetime.datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _parse(value: Any) -> Optional[datetime.datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        return None


def _json_loads(value: Any, default: Any) -> Any:
    try:
        parsed = json.loads(value) if value else default
    except (TypeError, ValueError):
        return default
    return parsed


def ensure_schema(conn: Optional[sqlite3.Connection] = None) -> None:
    """建表（幂等）。启动时调用一次，读写时也会兜底调用。"""
    target = conn or db.get_conn()
    target.executescript(SCHEMA)
    target.commit()


def _get_conn(conn: Optional[sqlite3.Connection]) -> sqlite3.Connection:
    if conn is not None:
        return conn
    ensure_schema()
    return db.get_conn()


def save_snapshot(
    account_id: str,
    shop_id: str,
    start_date: str,
    end_date: str,
    preview: Dict[str, Any],
    campaigns: List[Dict[str, Any]],
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    conn: Optional[sqlite3.Connection] = None,
    now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """写入 / 覆盖一份预览快照，返回同步元信息。"""
    target = _get_conn(conn)
    current = _now(now)
    synced_at = _iso(current)
    expires_at = _iso(current + datetime.timedelta(seconds=max(60, int(ttl_seconds))))
    payload = json.dumps(preview or {}, ensure_ascii=False, separators=(",", ":"), default=str)
    raw_campaigns = json.dumps(campaigns or [], ensure_ascii=False, separators=(",", ":"), default=str)
    target.execute(
        """
        INSERT INTO ad_copy_snapshots
            (account_id, shop_id, start_date, end_date, synced_at, expires_at,
             preview_json, campaigns_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_id, shop_id, start_date, end_date) DO UPDATE SET
            synced_at      = excluded.synced_at,
            expires_at     = excluded.expires_at,
            preview_json   = excluded.preview_json,
            campaigns_json = excluded.campaigns_json,
            updated_at     = excluded.updated_at
        """,
        (
            str(account_id or ""), str(shop_id or ""), str(start_date or ""),
            str(end_date or ""), synced_at, expires_at, payload, raw_campaigns,
            synced_at, synced_at,
        ),
    )
    # 只保留最近 30 天更新过的区间快照；旧区间再查会重新同步。
    target.execute(
        """
        DELETE FROM ad_copy_snapshots
        WHERE account_id = ? AND shop_id = ? AND updated_at < ?
        """,
        (
            str(account_id or ""), str(shop_id or ""),
            _iso(current - datetime.timedelta(days=RETENTION_DAYS)),
        ),
    )
    target.commit()
    return {
        "synced_at": synced_at,
        "expires_at": expires_at,
        "ttl_seconds": max(60, int(ttl_seconds)),
        "age_seconds": 0,
        "fresh": True,
        "pending_verify": int(((preview or {}).get("sync") or {}).get("pending_verify") or 0),
    }


def load_snapshot(
    account_id: str,
    shop_id: str,
    start_date: str,
    end_date: str,
    conn: Optional[sqlite3.Connection] = None,
    now: Optional[datetime.datetime] = None,
) -> Optional[Dict[str, Any]]:
    """读取本地快照；没有就返回 ``None``。

    返回 ``preview`` 已带上 ``sync`` 字段（source=local / fresh / 上次同步时间），
    前端据此提示「这是本地快照」。
    """
    target = _get_conn(conn)
    row = target.execute(
        """
        SELECT synced_at, expires_at, preview_json, campaigns_json
        FROM ad_copy_snapshots
        WHERE account_id = ? AND shop_id = ? AND start_date = ? AND end_date = ?
        """,
        (str(account_id or ""), str(shop_id or ""), str(start_date or ""), str(end_date or "")),
    ).fetchone()
    if not row:
        return None

    preview = _json_loads(row["preview_json"], {})
    if not isinstance(preview, dict):
        preview = {}
    campaigns = _json_loads(row["campaigns_json"], [])
    if not isinstance(campaigns, list):
        campaigns = []

    synced_at = str(row["synced_at"] or "")
    expires_at = str(row["expires_at"] or "")
    synced_dt = _parse(synced_at)
    expires_dt = _parse(expires_at)
    current = _now(now)
    age_seconds = max(0, int((current - synced_dt).total_seconds())) if synced_dt else 0
    fresh = bool(expires_dt and expires_dt > current)
    old_sync = preview.get("sync") if isinstance(preview.get("sync"), dict) else {}
    sync = {
        "synced_at": synced_at,
        "expires_at": expires_at,
        "ttl_seconds": int((expires_dt - synced_dt).total_seconds())
        if synced_dt and expires_dt else 0,
        "age_seconds": age_seconds,
        "fresh": fresh,
        "source": "local",
        "pending_verify": int(old_sync.get("pending_verify") or 0),
        "local_update_at": old_sync.get("local_update_at") or "",
        "local_update_count": int(old_sync.get("local_update_count") or 0),
    }
    preview["sync"] = sync
    return {"preview": preview, "campaigns": campaigns, "sync": sync}


def invalidate_snapshot(
    account_id: str,
    shop_id: str,
    start_date: str,
    end_date: str,
    conn: Optional[sqlite3.Connection] = None,
) -> None:
    """删除指定快照（需要彻底重拉时用）。"""
    target = _get_conn(conn)
    target.execute(
        """
        DELETE FROM ad_copy_snapshots
        WHERE account_id = ? AND shop_id = ? AND start_date = ? AND end_date = ?
        """,
        (str(account_id or ""), str(shop_id or ""), str(start_date or ""), str(end_date or "")),
    )
    target.commit()


def list_snapshots(shop_id: str, conn: Optional[sqlite3.Connection] = None) -> List[Dict[str, Any]]:
    """列出某店铺已有的本地快照，用于排查 / 后续做管理页。"""
    target = _get_conn(conn)
    rows = target.execute(
        """
        SELECT account_id, shop_id, start_date, end_date, synced_at, expires_at
        FROM ad_copy_snapshots WHERE shop_id = ?
        ORDER BY synced_at DESC
        """,
        (str(shop_id or ""),),
    ).fetchall()
    return [dict(row) for row in rows]
