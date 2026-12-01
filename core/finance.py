# -*- coding: utf-8 -*-
"""财务核算：结算数据 + 手工成本 + 汇率 → 利润。

这一层只做「算」和「存」，不碰网络（抓取在 ``core/finance_sync.py``）。

三条硬规则
----------
1. **同步只覆盖自动字段**。``purchase_cost`` / ``shipping_cost`` / ``other_cost`` /
   ``remark`` / ``exchange_rate`` 永远不出现在 ``ON CONFLICT DO UPDATE`` 的 SET 里，
   手动录的成本不可能被一次同步冲掉。
2. **计算只在后端做**。前端拿到的是算好的 ``net_rmb`` / ``profit_rmb`` /
   ``profit_rate`` / ``tax_base``，两边各算一遍迟早会漂移。
3. **税局口径可配置**。表达式用白名单字段 + 四则运算，自己解析，不用 ``eval``。
"""

from __future__ import annotations

import datetime
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import database as db

# ---------------------------------------------------------------------------
# 核算周期
# ---------------------------------------------------------------------------
PERIOD_MONTH = "month"
PERIOD_SETTLEMENT = "settlement"
PERIOD_TYPES = (PERIOD_MONTH, PERIOD_SETTLEMENT)

#: 结算周期的 period_key 形如 ``2026-11-17_2026-12-01``。
#: 为什么不直接用 settlementId？同一个结算周期，每个店铺的 settlementId 都不一样，
#: 用它做 key 会把「一个周期」拆成 N 行，没法横向对比。
_SETTLE_KEY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})$")


def now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def settlement_period_key(start: str, end: str) -> str:
    """把结算起止日拼成 period_key。"""
    return f"{(start or '').strip()}_{(end or '').strip()}"


def parse_settlement_key(key: str) -> Tuple[str, str]:
    """拆回 ``(start, end)``；格式不对返回 ``("", "")``。"""
    m = _SETTLE_KEY_RE.match((key or "").strip())
    return (m.group(1), m.group(2)) if m else ("", "")


def month_of(day: str) -> str:
    """``2026-11-17`` → ``2026-11``。"""
    return (day or "")[:7]


# ---------------------------------------------------------------------------
# 税局申报额：白名单表达式求值
# ---------------------------------------------------------------------------
#: 表达式里允许出现的字段。别往这里加「随便什么名字」——这是安全边界。
FORMULA_FIELDS = (
    "gross_sales", "refunds", "expense_total", "selling_fees", "ad_spend",
    "other_fees", "tax_amount", "net_proceeds", "transfer_amount",
    "beginning_balance", "purchase_cost", "shipping_cost", "other_cost",
)

_TOKEN_RE = re.compile(
    r"\s*(?:(\d+(?:\.\d+)?)|([A-Za-z_][A-Za-z0-9_.]*)|([+\-*/()]))"
)


class FormulaError(ValueError):
    """表达式非法（字段不认识 / 括号不配对 / 除零）。"""


def _tokenize(expr: str) -> List[Tuple[str, str]]:
    tokens: List[Tuple[str, str]] = []
    pos = 0
    text = (expr or "").strip()
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m:
            raise FormulaError(f"无法识别的字符：{text[pos:pos + 12]!r}")
        num, name, op = m.groups()
        if num is not None:
            tokens.append(("num", num))
        elif name is not None:
            tokens.append(("name", name))
        else:
            tokens.append(("op", op))
        pos = m.end()
    if not tokens:
        raise FormulaError("表达式为空")
    return tokens


class _Parser:
    """递归下降：expr := term (('+'|'-') term)* ; term := unary (('*'|'/') unary)*"""

    def __init__(self, tokens: List[Tuple[str, str]], values: Dict[str, float]):
        self.tokens = tokens
        self.i = 0
        self.values = values

    def peek(self) -> Optional[Tuple[str, str]]:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def take(self) -> Tuple[str, str]:
        tok = self.peek()
        if tok is None:
            raise FormulaError("表达式不完整")
        self.i += 1
        return tok

    def parse(self) -> float:
        val = self.expr()
        if self.peek() is not None:
            raise FormulaError(f"多余的内容：{self.peek()[1]}")
        return val

    def expr(self) -> float:
        val = self.term()
        while True:
            tok = self.peek()
            if tok and tok == ("op", "+"):
                self.take()
                val += self.term()
            elif tok and tok == ("op", "-"):
                self.take()
                val -= self.term()
            else:
                return val

    def term(self) -> float:
        val = self.unary()
        while True:
            tok = self.peek()
            if tok and tok == ("op", "*"):
                self.take()
                val *= self.unary()
            elif tok and tok == ("op", "/"):
                self.take()
                divisor = self.unary()
                if divisor == 0:
                    raise FormulaError("除数为 0")
                val /= divisor
            else:
                return val

    def unary(self) -> float:
        tok = self.peek()
        if tok and tok == ("op", "-"):
            self.take()
            return -self.unary()
        if tok and tok == ("op", "+"):
            self.take()
            return self.unary()
        return self.atom()

    def atom(self) -> float:
        kind, val = self.take()
        if kind == "num":
            return float(val)
        if kind == "name":
            if val not in self.values:
                raise FormulaError(f"不认识的字段：{val}")
            try:
                return float(self.values[val] or 0)
            except (TypeError, ValueError):
                return 0.0
        if val == "(":
            inner = self.expr()
            nxt = self.take()
            if nxt != ("op", ")"):
                raise FormulaError("括号不配对")
            return inner
        raise FormulaError(f"意外的符号：{val}")


def eval_formula(expr: str, values: Dict[str, float]) -> float:
    """安全求值。不认的字段直接抛 ``FormulaError``，绝不当 0 混过去。"""
    return _Parser(_tokenize(expr), values).parse()


def formula_values(row: Dict[str, Any]) -> Dict[str, float]:
    """把一行数据摊平成表达式可用的变量表。"""
    vals: Dict[str, float] = {}
    for key in FORMULA_FIELDS:
        try:
            vals[key] = float(row.get(key) or 0)
        except (TypeError, ValueError):
            vals[key] = 0.0
    # 支出统一存正数，公式里按减法用
    return vals


# ---------------------------------------------------------------------------
# 行计算
# ---------------------------------------------------------------------------
def compute_row(row: Dict[str, Any], rate: Optional[float] = None,
                formula: str = "") -> Dict[str, Any]:
    """给一行补上 ``net_rmb`` / ``profit_rmb`` / ``profit_rate`` / ``tax_base``。

    ``rate`` 优先用行内汇率（允许单行微调），没有才用周期汇率。
    """
    out = dict(row)
    # 行内汇率优先（允许单行微调），没有才用周期默认汇率
    try:
        r = float(row.get("exchange_rate") or 0)
    except (TypeError, ValueError):
        r = 0.0
    if not r and rate:
        r = float(rate)
    out["exchange_rate"] = r or None

    def _f(key: str) -> float:
        try:
            return float(row.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0

    cost = _f("purchase_cost") + _f("shipping_cost") + _f("other_cost")
    out["cost_rmb"] = round(cost, 2)

    # 没设汇率时，任何「折人民币」的数都算不出来 —— 必须给 None 让前端显示「—」。
    # 如果按 0 汇率算成 0.00，看起来就像「这个月回款 0 元」，比空着更容易误判。
    if not r:
        out["net_rmb"] = None
        out["profit_rmb"] = None
        out["profit_rate"] = None
        out["gross_rmb"] = None
        out["cost_rmb"] = round(cost, 2) if cost else None
        base = None
        if formula:
            try:
                base = eval_formula(formula, formula_values(row))
            except FormulaError:
                base = None
        out["tax_base"] = round(base, 2) if base is not None else None
        out["tax_base_rmb"] = None
        return out

    net_rmb = _f("net_proceeds") * r
    gross_rmb = _f("gross_sales") * r
    profit = net_rmb - cost
    out["net_rmb"] = round(net_rmb, 2)
    out["gross_rmb"] = round(gross_rmb, 2)
    out["profit_rmb"] = round(profit, 2)
    out["profit_rate"] = round(profit / gross_rmb, 4) if gross_rmb else None

    if formula:
        try:
            base = eval_formula(formula, formula_values(row))
        except FormulaError:
            base = None
        out["tax_base"] = round(base, 2) if base is not None else None
        out["tax_base_rmb"] = round(base * r, 2) if base is not None else None
    else:
        out["tax_base"] = None
        out["tax_base_rmb"] = None
    return out


# ---------------------------------------------------------------------------
# 汇率
# ---------------------------------------------------------------------------
def get_rate(period_type: str, period_key: str, currency: str = "JPY") -> Optional[float]:
    conn = db.get_conn()
    row = conn.execute(
        "SELECT rate FROM finance_exchange_rate "
        "WHERE period_type=? AND period_key=? AND currency=?",
        (period_type, period_key, currency),
    ).fetchone()
    return float(row["rate"]) if row and row["rate"] is not None else None


def set_rate(period_type: str, period_key: str, currency: str, rate: float,
             apply_all: bool = False, shop_ids: Optional[Iterable[str]] = None) -> int:
    """写周期汇率；``apply_all`` 时同时刷到该周期所有行（不动单行微调过的？也刷）。

    返回被更新的行数。
    """
    conn = db.get_conn()
    ts = now()
    conn.execute(
        """
        INSERT INTO finance_exchange_rate
            (period_type, period_key, currency, rate, source, updated_at)
        VALUES (?, ?, ?, ?, 'manual', ?)
        ON CONFLICT(period_type, period_key, currency) DO UPDATE SET
            rate = excluded.rate, source = 'manual', updated_at = excluded.updated_at
        """,
        (period_type, period_key, currency or "JPY", rate, ts),
    )
    n = 0
    if apply_all:
        n = conn.execute(
            "UPDATE finance_period_summary SET exchange_rate=?, updated_at=? "
            "WHERE period_type=? AND period_key=?",
            (rate, ts, period_type, period_key),
        ).rowcount
    elif shop_ids:
        for sid in shop_ids:
            n += conn.execute(
                "UPDATE finance_period_summary SET exchange_rate=?, updated_at=? "
                "WHERE period_type=? AND period_key=? AND shop_id=?",
                (rate, ts, period_type, period_key, str(sid)),
            ).rowcount
    conn.commit()
    return n


# ---------------------------------------------------------------------------
# 主表读写
# ---------------------------------------------------------------------------
_AUTO_FIELDS = (
    "period_start", "period_end", "settlement_id", "currency", "marketplace",
    "gross_sales", "refunds", "expense_total", "selling_fees", "ad_spend",
    "other_fees", "tax_amount", "net_proceeds", "transfer_amount",
    "beginning_balance", "sale_date_start", "sale_date_end",
    "sale_order_count", "sale_order_matched",
)

#: 手动字段白名单（行内编辑只认这些）
MANUAL_FIELDS = ("purchase_cost", "shipping_cost", "other_cost", "remark",
                 "exchange_rate")


def upsert_summary(shop_id: str, period_type: str, period_key: str,
                   values: Dict[str, Any], shop_name: str = "",
                   account_id: str = "", status: str = "ok",
                   error: str = "", raw: Any = None) -> None:
    """写入/更新一行的自动字段。

    ``purchase_cost`` 等手动字段**不在 SET 子句里**，所以同步一百次也不会被覆盖。
    """
    conn = db.get_conn()
    ts = now()
    cols = ["shop_id", "shop_name", "account_id", "period_type", "period_key"]
    args: List[Any] = [shop_id, shop_name, account_id, period_type, period_key]
    for f in _AUTO_FIELDS:
        cols.append(f)
        args.append(values.get(f))
    cols += ["sync_status", "sync_error", "last_sync_at", "raw_json",
             "created_at", "updated_at"]
    args += [status, error, ts, _dumps(raw), ts, ts]

    placeholders = ", ".join("?" for _ in cols)
    updates = ", ".join(f"{f}=excluded.{f}" for f in _AUTO_FIELDS)
    sql = (
        f"INSERT INTO finance_period_summary ({', '.join(cols)}) "
        f"VALUES ({placeholders}) "
        f"ON CONFLICT(shop_id, period_type, period_key) DO UPDATE SET "
        f"{updates}, shop_name=excluded.shop_name, "
        f"account_id=CASE WHEN excluded.account_id!='' THEN excluded.account_id "
        f"ELSE finance_period_summary.account_id END, "
        f"sync_status=excluded.sync_status, sync_error=excluded.sync_error, "
        f"last_sync_at=excluded.last_sync_at, raw_json=excluded.raw_json, "
        f"updated_at=excluded.updated_at"
    )
    conn.execute(sql, args)
    conn.commit()


def mark_failed(shop_id: str, period_type: str, period_key: str,
                error: str, shop_name: str = "") -> None:
    """同步失败：只标状态，不动已有数字（否则一次抖动会把上月数据清零）。"""
    mark_status(shop_id, period_type, period_key, "failed", error, shop_name)


def mark_status(shop_id: str, period_type: str, period_key: str,
                status: str, message: str = "", shop_name: str = "") -> None:
    """只改状态与原因，不碰任何金额字段。

    ``status`` 取值：
      - ``failed``   接口报错 / 超时（红色，需要重试）
      - ``skipped``  店铺在，但它的结算周期不是这一段（灰色，不是错误）
      - ``no_data``  赛狐没有该周期的数据，或该店铺不在当前账号下
    """
    conn = db.get_conn()
    ts = now()
    conn.execute(
        """
        INSERT INTO finance_period_summary
            (shop_id, shop_name, period_type, period_key, sync_status,
             sync_error, last_sync_at, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(shop_id, period_type, period_key) DO UPDATE SET
            sync_status=excluded.sync_status, sync_error=excluded.sync_error,
            last_sync_at=excluded.last_sync_at, updated_at=excluded.updated_at
        """,
        (shop_id, shop_name, period_type, period_key, status, message, ts, ts, ts),
    )
    conn.commit()


def _dumps(obj: Any) -> str:
    if obj is None:
        return ""
    try:
        import json

        return json.dumps(obj, ensure_ascii=False)[:200000]
    except (TypeError, ValueError):
        return ""


def get_tax_formula(marketplace: str = "") -> Tuple[str, str]:
    """返回 ``(expression, name)``：先找站点专属，没有用 default。"""
    conn = db.get_conn()
    key = (marketplace or "").strip()
    row = None
    if key:
        row = conn.execute(
            "SELECT expression, name FROM finance_tax_formula WHERE marketplace=?",
            (key,),
        ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT expression, name FROM finance_tax_formula WHERE marketplace='default'"
        ).fetchone()
    if row is None:
        from core.database import DEFAULT_TAX_FORMULA

        return DEFAULT_TAX_FORMULA, "默认"
    return row["expression"], row["name"]


def save_tax_formula(marketplace: str, expression: str, name: str = "",
                     note: str = "") -> None:
    """保存前先校验：跑一遍空值，字段不认识就抛错，别等算的时候才炸。"""
    eval_formula(expression, {k: 0 for k in FORMULA_FIELDS})
    conn = db.get_conn()
    conn.execute(
        """
        INSERT INTO finance_tax_formula
            (marketplace, name, expression, note, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(marketplace) DO UPDATE SET
            name=excluded.name, expression=excluded.expression,
            note=excluded.note, updated_at=excluded.updated_at
        """,
        (marketplace or "default", name or marketplace or "默认",
         expression, note, now()),
    )
    conn.commit()


def list_rows(period_type: str, period_key: str,
              shop_ids: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """取某周期的全部行（已算好利润）。"""
    conn = db.get_conn()
    sql = ("SELECT * FROM finance_period_summary "
           "WHERE period_type=? AND period_key=?")
    args: List[Any] = [period_type, period_key]
    ids = [str(x) for x in (shop_ids or []) if str(x).strip()]
    if ids:
        sql += f" AND shop_id IN ({', '.join('?' for _ in ids)})"
        args += ids
    sql += " ORDER BY shop_id"
    rows = [dict(r) for r in conn.execute(sql, args).fetchall()]

    # 有数据的排前面。否则 16 家店里只有 2 家有数，剩下 14 行全是「—」，
    # 真正要看的行被冲到看不见的地方。
    _rank = {"ok": 0, "failed": 1, "skipped": 2, "no_data": 3}
    rows.sort(key=lambda r: (_rank.get(str(r.get("sync_status") or ""), 4),
                             str(r.get("shop_name") or r.get("shop_id") or "")))

    period_rate = None
    if rows:
        period_rate = get_rate(period_type, period_key, rows[0].get("currency") or "JPY")
    out = []
    for r in rows:
        expr, _name = get_tax_formula(_marketplace_key(r))
        out.append(compute_row(r, rate=period_rate, formula=expr))
    return out


def _marketplace_key(row: Dict[str, Any]) -> str:
    """赛狐给的是「日本 / 美国」，配置表也按这个存。"""
    return str(row.get("marketplace") or "").strip()


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """KPI 汇总。利润率用总额重算，不是各行利润率取平均。"""
    def _sum(key: str) -> float:
        return round(sum(float(r.get(key) or 0) for r in rows), 2)

    # 一行都没设汇率时，人民币口径的合计没有意义，给 None 让前端显示「—」+ 提示设汇率，
    # 而不是显示 0.00（会被误读成「这个月没回款」）。
    has_rate = any(r.get("exchange_rate") for r in rows)
    gross_rmb = round(sum(
        float(r.get("gross_sales") or 0) * float(r.get("exchange_rate") or 0)
        for r in rows), 2) if has_rate else None
    profit = _sum("profit_rmb") if has_rate else None
    ok = sum(1 for r in rows if r.get("sync_status") == "ok")
    failed = sum(1 for r in rows if r.get("sync_status") == "failed")
    skipped = sum(1 for r in rows if r.get("sync_status") == "skipped")
    no_data = sum(1 for r in rows if r.get("sync_status") == "no_data")
    return {
        "shops": len(rows),
        "ok": ok,
        "failed": failed,
        "skipped": skipped,
        "no_data": no_data,
        "pending": len(rows) - ok - failed - skipped - no_data,
        "gross_sales": _sum("gross_sales"),
        "refunds": _sum("refunds"),
        "expense_total": _sum("expense_total"),
        "selling_fees": _sum("selling_fees"),
        "ad_spend": _sum("ad_spend"),
        "other_fees": _sum("other_fees"),
        "tax_amount": _sum("tax_amount"),
        "net_proceeds": _sum("net_proceeds"),
        "tax_base": _sum("tax_base"),
        # 手工成本按原币种合计（表格里显示的就是原币），人民币口径看 cost_rmb
        "purchase_cost": _sum("purchase_cost"),
        "shipping_cost": _sum("shipping_cost"),
        "other_cost": _sum("other_cost"),
        "gross_rmb": gross_rmb,
        "net_rmb": _sum("net_rmb") if has_rate else None,
        "cost_rmb": _sum("cost_rmb") if has_rate else None,
        "profit_rmb": profit,
        "profit_rate": round(profit / gross_rmb, 4) if (gross_rmb and profit is not None) else None,
    }


def update_costs(shop_id: str, period_type: str, period_key: str,
                 values: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """行内编辑保存。只更新请求里出现的字段，返回重算后的整行。"""
    conn = db.get_conn()
    sets, args = [], []
    for key in MANUAL_FIELDS:
        if key not in values:
            continue
        val = values[key]
        if key == "remark":
            sets.append("remark=?")
            args.append(str(val or "")[:500])
        elif key == "exchange_rate":
            if val in (None, ""):
                sets.append("exchange_rate=NULL")
            else:
                sets.append("exchange_rate=?")
                args.append(float(val))
        else:
            sets.append(f"{key}=?")
            args.append(round(float(val or 0), 2))
    if not sets:
        return None
    sets.append("updated_at=?")
    args.append(now())
    args += [shop_id, period_type, period_key]
    n = conn.execute(
        f"UPDATE finance_period_summary SET {', '.join(sets)} "
        f"WHERE shop_id=? AND period_type=? AND period_key=?",
        args,
    ).rowcount
    conn.commit()
    if not n:
        return None
    rows = [r for r in list_rows(period_type, period_key, [shop_id])]
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# 明细行
# ---------------------------------------------------------------------------
def replace_details(shop_id: str, period_type: str, period_key: str,
                    items: Iterable[Dict[str, Any]]) -> int:
    """整批替换某店铺某周期的明细（明细是抓来的，覆盖没风险）。"""
    conn = db.get_conn()
    ts = now()
    conn.execute(
        "DELETE FROM finance_period_detail "
        "WHERE shop_id=? AND period_type=? AND period_key=?",
        (shop_id, period_type, period_key),
    )
    n = 0
    for it in items:
        code = str(it.get("item_code") or "").strip()
        if not code:
            continue
        conn.execute(
            """
            INSERT INTO finance_period_detail
                (shop_id, period_type, period_key, item_code, item_name,
                 group_name, amount, order_count, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(shop_id, period_type, period_key, item_code) DO UPDATE SET
                item_name=excluded.item_name, group_name=excluded.group_name,
                amount=excluded.amount, order_count=excluded.order_count
            """,
            (shop_id, period_type, period_key, code,
             str(it.get("item_name") or ""), str(it.get("group_name") or ""),
             float(it.get("amount") or 0), int(it.get("order_count") or 0), ts),
        )
        n += 1
    conn.commit()
    return n


def get_details(shop_id: str, period_type: str, period_key: str) -> List[Dict[str, Any]]:
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT item_code, item_name, group_name, amount, order_count "
        "FROM finance_period_detail "
        "WHERE shop_id=? AND period_type=? AND period_key=? "
        "ORDER BY ABS(amount) DESC",
        (shop_id, period_type, period_key),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 周期列表
# ---------------------------------------------------------------------------
def list_periods(period_type: str) -> List[Dict[str, Any]]:
    """周期下拉数据。

    - ``month``：库里已有的月份 + 最近 24 个月（保证新月份也能选）
    - ``settlement``：库里已有的结算周期（起止日 + 涉及店铺数 + 结算 ID）
    """
    conn = db.get_conn()
    if period_type == PERIOD_MONTH:
        rows = conn.execute(
            "SELECT period_key, COUNT(*) AS n FROM finance_period_summary "
            "WHERE period_type='month' GROUP BY period_key ORDER BY period_key DESC"
        ).fetchall()
        has_data = {r["period_key"] for r in rows if r["n"]}
        keys = set(has_data)
        today = datetime.date.today()
        y, m = today.year, today.month
        for _ in range(24):
            keys.add(f"{y:04d}-{m:02d}")
            m -= 1
            if m == 0:
                y, m = y - 1, 12
        out = []
        for k in sorted(keys, reverse=True):
            out.append({"period_key": k, "label": k, "start": f"{k}-01",
                        "end": _month_end(k), "settlement_id": "",
                        "has_data": k in has_data})
        return out

    rows = conn.execute(
        """
        SELECT period_key, MIN(period_start) AS start, MAX(period_end) AS end,
               COUNT(DISTINCT shop_id) AS shops,
               GROUP_CONCAT(DISTINCT settlement_id) AS sids
        FROM finance_period_summary
        WHERE period_type='settlement'
        GROUP BY period_key
        ORDER BY start DESC
        """
    ).fetchall()
    out = []
    for r in rows:
        sids = [s for s in (r["sids"] or "").split(",") if s][:3]
        out.append({
            "period_key": r["period_key"],
            "label": f"{r['start']} ~ {r['end']}",
            "start": r["start"], "end": r["end"],
            "shops": r["shops"],
            "settlement_id": " / ".join(sids),
        })
    return out


def _month_end(month: str) -> str:
    y, m = int(month[:4]), int(month[5:7])
    nxt = datetime.date(y + (m == 12), 1 if m == 12 else m + 1, 1)
    return (nxt - datetime.timedelta(days=1)).isoformat()
