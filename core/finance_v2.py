"""财务核算 v2.18：月度利润 + 结算对账 两张独立表的数据层。

设计原则（与旧 ``core/finance.py`` 的区别）：

* **职责分离**：月度利润表只放「按自然月算利润」需要的字段，结算对账表只放
  「一张结算单对不对得上银行打款」需要的字段。两张表互不覆盖。
* **同步只写自动字段**：``upsert_month`` / ``upsert_settlement`` 的 SQL 里
  根本不出现成本、汇率、对账状态这些列，所以手动录入的数据永远不会被冲掉。
  这不是「注意一下」，是写死在语句里的。
* **算不出来的给 None，不给 0**：没设汇率时人民币金额一律 None，前端显示「—」。
  按 0 算会让人误读成「这个月没回款」。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, Iterable, List, Optional

from core import database as db
from core.finance import get_rate, set_rate  # 复用汇率表与表达式解析

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
SYNC_OK = "ok"
SYNC_NO_PERMISSION = "no_permission"   # 赛狐返回空：该店在当前账号下没有财务数据
SYNC_FAILED = "failed"
SYNC_PENDING = "pending"

RECONCILE_LABELS = {
    "pending": "待打款",
    "matched": "已到账核销",
    "diff": "金额有差异",
}
RECONCILE_VALUES = tuple(RECONCILE_LABELS.keys())

#: 同步会覆盖的列（手动字段刻意不在其中）
AUTO_MONTH_FIELDS = (
    "shop_name", "currency", "marketplace_id", "marketplace",
    "gross_sales", "refunds", "sales_tax", "commission", "ad_spend", "other_fees",
    "shipping_credits", "points_cost", "income_total", "expense_total", "tax_total",
    "net_revenue", "transfer_total", "check_state",
    "sync_status", "sync_error", "raw_json", "synced_at", "updated_at",
)
#: 手动录入的列（update_month_manual 只认这几个）
MANUAL_MONTH_FIELDS = (
    "exchange_rate", "purchase_cost", "shipping_cost", "other_cost", "remark",
)

AUTO_SETTLE_FIELDS = (
    "shop_name", "account_type", "account_type_str", "currency", "marketplace_id",
    "period_start", "period_end", "period_start_full", "period_end_full",
    "processing_status", "processing_status_str",
    "beginning_balance", "gross_sales", "refunds", "expenditure", "net_income",
    "reserve_amount", "reserve_is_derived", "transfer_amount", "ending_balance",
    "transfer_status_str", "transfer_date", "transfer_date_full",
    "sync_status", "sync_error", "raw_json", "synced_at", "updated_at",
)
MANUAL_SETTLE_FIELDS = (
    "actual_rate", "actual_rmb", "reconcile_status", "remark",
)


def _now() -> str:
    from core.finance import now
    return now()


def _conn() -> sqlite3.Connection:
    return db.get_conn()


def _f(row: Dict[str, Any], key: str) -> float:
    try:
        return float(row.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _dumps(obj: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------
# 月度利润：计算
# ---------------------------------------------------------------------------
def compute_month_row(row: Dict[str, Any], default_rate: Optional[float] = None,
                      include_tax_in_invoice: bool = False) -> Dict[str, Any]:
    """给月度行补上折算与利润字段。

    口径（与用户确认过）：

    * 净销售额 = 销售额 + 退款（退款本身是负数，所以是加）
    * 平台净收入 = ``collection``，已在赛狐侧算好，不自己重算
    * 经营净利润 = 平台净收入 × 汇率 − 采购 − 运费 − 其他线下
    * 净利润率 = 经营净利润 ÷ (净销售额 × 汇率)
    """
    out = dict(row)

    rate = row.get("exchange_rate")
    try:
        rate = float(rate) if rate not in (None, "") else None
    except (TypeError, ValueError):
        rate = None
    if not rate:
        rate = default_rate
    out["exchange_rate"] = rate

    gross_sales = _f(row, "gross_sales")
    refunds = _f(row, "refunds")          # 负数
    sales_tax = _f(row, "sales_tax")
    net_sales = gross_sales + refunds

    # 开票参考：默认不含税（净销售额），可切换含税
    out["net_sales"] = round(net_sales, 2)
    out["invoice_amount"] = round(net_sales + (sales_tax if include_tax_in_invoice else 0), 2)

    cost = _f(row, "purchase_cost") + _f(row, "shipping_cost") + _f(row, "other_cost")
    out["cost_rmb"] = round(cost, 2)

    net_revenue = _f(row, "net_revenue")
    if not rate or row.get("sync_status") not in (None, SYNC_OK):
        # 没汇率 / 这家店没拉到数据：人民币口径一律 None，绝不按 0 算。
        # 按 0 算会显示「净利润 0.00」，被误读成「这个月白干了」。
        out["net_revenue_rmb"] = None
        out["profit_rmb"] = None
        out["profit_rate"] = None
        out["net_sales_rmb"] = None
        return out

    net_revenue_rmb = net_revenue * rate
    net_sales_rmb = net_sales * rate
    profit = net_revenue_rmb - cost

    out["net_revenue_rmb"] = round(net_revenue_rmb, 2)
    out["net_sales_rmb"] = round(net_sales_rmb, 2)
    out["profit_rmb"] = round(profit, 2)
    out["profit_rate"] = round(profit / net_sales_rmb, 4) if net_sales_rmb else None
    return out


def summarize_months(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """月度 KPI 合计。利润率用总额重算，不是各行利润率取平均。"""
    def _sum(key: str) -> float:
        return round(sum(float(r.get(key) or 0) for r in rows), 2)

    has_rate = any(r.get("exchange_rate") for r in rows)
    ok = sum(1 for r in rows if r.get("sync_status") == SYNC_OK)
    no_perm = sum(1 for r in rows if r.get("sync_status") == SYNC_NO_PERMISSION)
    failed = sum(1 for r in rows if r.get("sync_status") == SYNC_FAILED)

    net_sales_rmb = _sum("net_sales_rmb") if has_rate else None
    profit = _sum("profit_rmb") if has_rate else None
    return {
        "shops": len(rows),
        "ok": ok,
        "no_permission": no_perm,
        "failed": failed,
        "pending": len(rows) - ok - no_perm - failed,
        "gross_sales": _sum("gross_sales"),
        "refunds": _sum("refunds"),
        "sales_tax": _sum("sales_tax"),
        "commission": _sum("commission"),
        "ad_spend": _sum("ad_spend"),
        "other_fees": _sum("other_fees"),
        "net_revenue": _sum("net_revenue"),
        "net_sales": _sum("net_sales"),
        "invoice_amount": _sum("invoice_amount"),
        "net_revenue_rmb": _sum("net_revenue_rmb") if has_rate else None,
        "net_sales_rmb": net_sales_rmb,
        "cost_rmb": _sum("cost_rmb"),
        "purchase_cost": _sum("purchase_cost"),
        "shipping_cost": _sum("shipping_cost"),
        "other_cost": _sum("other_cost"),
        "profit_rmb": profit,
        "profit_rate": round(profit / net_sales_rmb, 4)
        if (net_sales_rmb and profit is not None) else None,
    }


# ---------------------------------------------------------------------------
# 结算对账：计算
# ---------------------------------------------------------------------------
def compute_settlement_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """补「本期净收入」与「推算预留金额」。

    赛狐的 ``accountNetIncome`` **包含期初余额**（实测：期初 657,155 + 收支
    172,424 = 829,579 = accountNetIncome = transferAmount），所以不能用它当
    本期净收入，否则做勾稽时会把期初算两遍。

    本期净收入 = accountIncome + accountRefund + accountExpenditure
    预留金额   = 期初余额 + 本期净收入 − 应转账（差额即亚马逊扣留/释放的钱）
    """
    out = dict(row)

    net_income = _f(row, "gross_sales") + _f(row, "refunds") + _f(row, "expenditure")
    out["net_income"] = round(net_income, 2)

    beginning = _f(row, "beginning_balance")
    transfer = _f(row, "transfer_amount")
    # 只有已结算且拿到转账额的才算得出预留；进行中的结算单不给假数
    if row.get("processing_status_str") == "已结算" or transfer:
        out["reserve_amount"] = round(beginning + net_income - transfer, 2)
    else:
        out["reserve_amount"] = None
    out["reserve_is_derived"] = 1
    return out


def summarize_settlements(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    def _sum(key: str) -> float:
        return round(sum(float(r.get(key) or 0) for r in rows), 2)

    closed = [r for r in rows if r.get("processing_status_str") == "已结算"]
    open_rows = [r for r in rows if r.get("processing_status_str") != "已结算"]
    # 实际到账是出纳手工录的：一张都没录时给 None，前端显示「—」。
    # 按 0 显示会让人误读成「一分钱没收到」。
    reconciled = [r for r in rows if r.get("actual_rmb") is not None]
    return {
        "count": len(rows),
        "closed": len(closed),
        "open": len(open_rows),
        "reconciled": len(reconciled),
        "beginning_balance": _sum("beginning_balance"),
        "gross_sales": _sum("gross_sales"),
        "refunds": _sum("refunds"),
        "expenditure": _sum("expenditure"),
        "net_income": _sum("net_income"),
        "reserve_amount": _sum("reserve_amount"),
        "transfer_amount": _sum("transfer_amount"),
        "actual_rmb": _sum("actual_rmb") if reconciled else None,
        # 在途 = 未结算的净收入 + 未结算的预留
        "open_net_income": round(sum(float(r.get("net_income") or 0) for r in open_rows), 2),
        "open_reserve": round(sum(float(r.get("reserve_amount") or 0) for r in open_rows), 2),
    }


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------
def upsert_month(shop_id: str, biz_month: str, values: Dict[str, Any]) -> None:
    """写入/更新一个月度行。**只写 AUTO_MONTH_FIELDS**，手动字段原样保留。"""
    ts = _now()
    payload = {k: values.get(k) for k in AUTO_MONTH_FIELDS if k in values}
    payload["synced_at"] = payload.get("synced_at") or ts
    payload["updated_at"] = ts

    cols = ["shop_id", "biz_month", "created_at"] + list(payload.keys())
    marks = ",".join("?" * len(cols))
    updates = ",".join(f"{c}=excluded.{c}" for c in payload.keys())

    sql = (f"INSERT INTO monthly_profit_records ({','.join(cols)}) VALUES ({marks}) "
           f"ON CONFLICT(shop_id, biz_month) DO UPDATE SET {updates}")
    args = [shop_id, biz_month, ts] + list(payload.values())

    conn = _conn()
    conn.execute(sql, args)
    conn.commit()


def upsert_settlement(shop_id: str, settlement_id: str, values: Dict[str, Any]) -> None:
    """写入/更新一张结算单。**只写 AUTO_SETTLE_FIELDS**，出纳对账字段保留。"""
    ts = _now()
    payload = {k: values.get(k) for k in AUTO_SETTLE_FIELDS if k in values}
    payload["synced_at"] = payload.get("synced_at") or ts
    payload["updated_at"] = ts

    cols = ["shop_id", "settlement_id", "created_at"] + list(payload.keys())
    marks = ",".join("?" * len(cols))
    updates = ",".join(f"{c}=excluded.{c}" for c in payload.keys())

    sql = (f"INSERT INTO settlement_reconciliations ({','.join(cols)}) VALUES ({marks}) "
           f"ON CONFLICT(shop_id, settlement_id) DO UPDATE SET {updates}")
    args = [shop_id, settlement_id, ts] + list(payload.values())

    conn = _conn()
    conn.execute(sql, args)
    conn.commit()


def update_month_manual(shop_id: str, biz_month: str,
                        values: Dict[str, Any]) -> Dict[str, Any]:
    """只更新传入的手动字段，没传的保持原样。"""
    sets, args = [], []
    for key in MANUAL_MONTH_FIELDS:
        if key not in values:
            continue
        val = values[key]
        if key == "remark":
            val = str(val or "")[:200]
        elif key == "exchange_rate":
            val = _to_float(val)
        else:
            val = _to_float(val) or 0.0
        sets.append(f"{key}=?")
        args.append(val)
    if not sets:
        return {"ok": False, "error": "没有可更新的字段"}
    sets.append("updated_at=?")
    args.append(_now())
    args.extend([shop_id, biz_month])

    conn = _conn()
    conn.execute(f"UPDATE monthly_profit_records SET {','.join(sets)} "
                 f"WHERE shop_id=? AND biz_month=?", args)
    conn.commit()
    return {"ok": True}


def update_settlement_manual(shop_id: str, settlement_id: str,
                             values: Dict[str, Any]) -> Dict[str, Any]:
    sets, args = [], []
    for key in MANUAL_SETTLE_FIELDS:
        if key not in values:
            continue
        val = values[key]
        if key == "remark":
            val = str(val or "")[:200]
        elif key == "reconcile_status":
            val = str(val or "pending")
            if val not in RECONCILE_VALUES:
                val = "pending"
        else:
            val = _to_float(val)
        sets.append(f"{key}=?")
        args.append(val)
    if not sets:
        return {"ok": False, "error": "没有可更新的字段"}
    sets.append("updated_at=?")
    args.append(_now())
    args.extend([shop_id, settlement_id])

    conn = _conn()
    conn.execute(f"UPDATE settlement_reconciliations SET {','.join(sets)} "
                 f"WHERE shop_id=? AND settlement_id=?", args)
    conn.commit()
    return {"ok": True}


def _to_float(val: Any) -> Optional[float]:
    if val in (None, ""):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def set_month_status(shop_id: str, shop_name: str, biz_month: str,
                     status: str, message: str = "") -> None:
    """标记无权限/失败。已存在的行只改状态，不清空已有数字。"""
    ts = _now()
    conn = _conn()
    conn.execute(
        "INSERT INTO monthly_profit_records "
        "(shop_id, shop_name, biz_month, sync_status, sync_error, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(shop_id, biz_month) DO UPDATE SET "
        "shop_name=excluded.shop_name, sync_status=excluded.sync_status, "
        "sync_error=excluded.sync_error, updated_at=excluded.updated_at",
        (shop_id, shop_name, biz_month, status, message[:300], ts, ts))
    conn.commit()


def set_settlement_status(shop_id: str, shop_name: str, settlement_id: str,
                          status: str, message: str = "") -> None:
    ts = _now()
    conn = _conn()
    conn.execute(
        "INSERT INTO settlement_reconciliations "
        "(shop_id, shop_name, settlement_id, sync_status, sync_error, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(shop_id, settlement_id) DO UPDATE SET "
        "shop_name=excluded.shop_name, sync_status=excluded.sync_status, "
        "sync_error=excluded.sync_error, updated_at=excluded.updated_at",
        (shop_id, shop_name, settlement_id, status, message[:300], ts, ts))
    conn.commit()


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------
def _month_rate(biz_month: str, currency: str = "JPY") -> Optional[float]:
    try:
        return get_rate("month", biz_month, currency or "JPY")
    except Exception:  # noqa: BLE001
        return None


def list_months(biz_month: str, shop_ids: Optional[Iterable[str]] = None,
                include_tax_in_invoice: bool = False) -> List[Dict[str, Any]]:
    """一个月度下的所有店铺行（含未同步的占位行）。"""
    conn = _conn()
    conn.row_factory = sqlite3.Row
    sql = "SELECT * FROM monthly_profit_records WHERE biz_month=?"
    args: List[Any] = [biz_month]
    ids = [str(x) for x in (shop_ids or []) if str(x).strip()]
    if ids:
        sql += f" AND shop_id IN ({','.join('?' * len(ids))})"
        args.extend(ids)
    sql += (" ORDER BY CASE sync_status WHEN 'ok' THEN 0 WHEN 'failed' THEN 1 "
            "WHEN 'no_permission' THEN 2 ELSE 3 END, shop_name")
    rows = [dict(r) for r in conn.execute(sql, args).fetchall()]

    out = []
    for r in rows:
        rate = r.get("exchange_rate") or _month_rate(biz_month, r.get("currency") or "JPY")
        out.append(compute_month_row(r, rate, include_tax_in_invoice))
    return out


def list_settlements(start: str, end: str, time_type: str = "settlementStartTime",
                     shop_ids: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """按结算开始日 / 转账日 / 结算结束日筛结算单。"""
    col = {
        "settlementStartTime": "period_start",
        "transferTime": "transfer_date",
        "settlementEndTime": "period_end",
    }.get(time_type, "period_start")

    conn = _conn()
    conn.row_factory = sqlite3.Row
    sql = (f"SELECT * FROM settlement_reconciliations "
           f"WHERE {col} IS NOT NULL AND {col} <> '' AND {col} BETWEEN ? AND ?")
    args: List[Any] = [start, end]
    ids = [str(x) for x in (shop_ids or []) if str(x).strip()]
    if ids:
        sql += f" AND shop_id IN ({','.join('?' * len(ids))})"
        args.extend(ids)
    sql += " ORDER BY period_start DESC, shop_name, settlement_id DESC"
    rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
    return [compute_settlement_row(r) for r in rows]


def get_month_row(shop_id: str, biz_month: str) -> Optional[Dict[str, Any]]:
    conn = _conn()
    conn.row_factory = sqlite3.Row
    r = conn.execute("SELECT * FROM monthly_profit_records WHERE shop_id=? AND biz_month=?",
                     (shop_id, biz_month)).fetchone()
    return dict(r) if r else None


def list_month_keys(limit: int = 36) -> List[Dict[str, Any]]:
    """可选月份列表，带 has_data 标记（前端首次打开自动落到最近有数据的月份）。"""
    conn = _conn()
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT biz_month, COUNT(*) n, "
        "SUM(CASE WHEN sync_status='ok' THEN 1 ELSE 0 END) ok "
        "FROM monthly_profit_records GROUP BY biz_month ORDER BY biz_month DESC"
    ).fetchall()
    have = {r["biz_month"]: (r["n"], r["ok"]) for r in rows}

    # 从当前月往前补足 24 个月，保证没同步过的月份也能选
    from core.finance import now as _n
    cur = _n()[:7]
    out = []
    y, m = int(cur[:4]), int(cur[5:7])
    for _ in range(limit):
        key = f"{y:04d}-{m:02d}"
        n, ok = have.get(key, (0, 0))
        out.append({"period_key": key, "label": key, "has_data": ok > 0,
                    "shops": n, "ok": ok})
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    return out


def set_month_rate(biz_month: str, rate: float, currency: str = "JPY",
                   apply_all: bool = True) -> int:
    """设置本月默认汇率；apply_all=True 时同时刷到已有行的行内汇率。"""
    set_rate("month", biz_month, currency or "JPY", rate)
    if not apply_all:
        return 0
    conn = _conn()
    cur = conn.execute(
        "UPDATE monthly_profit_records SET exchange_rate=?, updated_at=? WHERE biz_month=?",
        (rate, _now(), biz_month))
    conn.commit()
    return cur.rowcount


# ---------------------------------------------------------------------------
# 旧数据迁移
# ---------------------------------------------------------------------------
def migrate_legacy_costs() -> Dict[str, int]:
    """把旧表 ``finance_period_summary`` 的手动成本搬到月度表。

    只搬 month 类型的行；结算类型的成本本来就不该存在，跳过。
    已存在的月度行不覆盖成本（用户可能已经在新表里改过）。
    """
    conn = _conn()
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT shop_id, shop_name, period_key, currency, exchange_rate, "
        "purchase_cost, shipping_cost, other_cost, remark "
        "FROM finance_period_summary WHERE period_type='month'"
    ).fetchall()

    moved, skipped = 0, 0
    ts = _now()
    for r in rows:
        has_cost = any(float(r[k] or 0) for k in
                       ("purchase_cost", "shipping_cost", "other_cost"))
        has_remark = bool((r["remark"] or "").strip())
        has_rate = r["exchange_rate"] is not None
        if not (has_cost or has_remark or has_rate):
            continue

        exists = conn.execute(
            "SELECT id FROM monthly_profit_records WHERE shop_id=? AND biz_month=?",
            (r["shop_id"], r["period_key"])).fetchone()
        if exists:
            skipped += 1
            continue

        conn.execute(
            "INSERT INTO monthly_profit_records "
            "(shop_id, shop_name, biz_month, currency, exchange_rate, "
            "purchase_cost, shipping_cost, other_cost, remark, "
            "sync_status, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)",
            (r["shop_id"], r["shop_name"], r["period_key"], r["currency"] or "JPY",
             r["exchange_rate"], r["purchase_cost"] or 0, r["shipping_cost"] or 0,
             r["other_cost"] or 0, r["remark"] or "", ts, ts))
        moved += 1
    conn.commit()
    return {"moved": moved, "skipped": skipped, "scanned": len(rows)}
