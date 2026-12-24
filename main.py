"""Amazon Bulk Operations Ads Generator —— FastAPI 主入口（v2.7.0）。

一键运行：``python main.py``
启动后自动在浏览器打开 http://127.0.0.1:8000

版本线说明
--------------------------------------------------------------------
GitHub 上的最后一个旧版发布为 **v10.0.0**（commit c60aff0，2026-10-30），
属于「Excel → Bulk 单文件生成器」版本线。之后项目按功能模块重新编号为
v2.x 系列；当前 **v2.7.0** 已包含多账号同步、本地商品库、自动/手动广告
双模块、接口直接创建与父 SKU 广告开启状态判定。详见 CHANGELOG.md。

v2.0 升级（重大）
--------------------------------------------------------------------
1. **赛狐 API 接入**：不再需要手动下载 Excel，通过赛狐底层 API 自动拉取商品和搜索词数据。
2. **本地 SQLite 持久化**：商品库和每日搜索词报告持久化存储，支持增量去重。
3. **APScheduler 定时任务**：商品每周一 03:00 增量同步，搜索词每日 02:00 自动拉取。
4. **双模块驱动**：
   - **自动广告模块**：从本地数据库读取商品，保留 v1~v10 全部能力。
   - **手动广告模块**（全新）：搜索词出单分析工作台 + 一键创建手动关键词广告。
5. **Cookie 管理**：支持 Playwright CDP 自动抓取 + 手动粘贴两种方式。

保留 v1~v10 全部修复：
- v10 临时 ID 非纯数字校验（``c`` 前缀）
- v9 表头与官方 31 列逐字对齐
- v8 实体层级/投放表达式受控值修正
- v7 离线名词词库 + 动态重匹配
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from typing import Any, Dict, List, Optional, Set

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from core.budget_engine import build_shop_payload
from core.bulk_generator import generate_bulk_excel, generate_manual_keyword_bulk
from core.parser import parse_sellfox_excel_multi_shop
from core.translator import noun_matcher
from core import ad_coverage
from core import app_log
from core import ad_copy as adc
from core import ad_copy_store as adcs
from core import category_ads as cat_ads
from core import cookie_keepalive as ka
from core import database as db
from core import paths
from core import product_category as pcat
from core import sellfox_client as sf
from core import sync_service
from core import scheduler
from core import shop_daily
from core import weekly_queue
from core import attack_queue
from core import toolbox
from core import finance
from core import finance_sync
from core import finance_v2 as finance2
from core import finance_sync_v2 as finance_sync2

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

# 版本号唯一来源：FastAPI 元数据与 /api/health 都读它，避免两处硬编码漂移。
# 发布新版本时请同步更新 CHANGELOG.md 与 docs/RELEASE_NOTES_*.md。
__version__ = "2.33.0"

app = FastAPI(
    title="Amazon SP Bulk Ads Generator",
    description="赛狐 ERP 数据同步 + 自动/手动广告双模块工作台",
    version=__version__,
)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# 本地只读工具箱页面可能以 file:// 打开并访问 127.0.0.1:8000，允许跨域读取（只读接口，不暴露写操作）。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _log_requests(request: Request, call_next):
    """记录接口耗时/异常；写操作自动落一条操作审计。"""
    path = request.url.path
    started = time.time()
    status_code = 500
    failed = False
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    except Exception as exc:  # noqa: BLE001
        failed = True
        app_log.log_exception("api", f"未处理异常 {request.method} {path}", exc)
        raise
    finally:
        if not failed and path.startswith("/api/"):
            elapsed_ms = int((time.time() - started) * 1000)
            app_log.record_http(
                request.method, path, status_code, elapsed_ms,
                str(request.url.query or ""),
            )


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class ExportRequest(BaseModel):
    products: List[Dict[str, Any]]
    settings: Dict[str, Any] = {}


class ManualAdExportRequest(BaseModel):
    """手动广告 Bulk 导出请求。"""
    campaigns: List[Dict[str, Any]]
    settings: Dict[str, Any] = {}


class ManualAdCreateRequest(BaseModel):
    """手动广告接口直推赛狐请求。"""
    shop_id: str
    campaigns: List[Dict[str, Any]]
    settings: Dict[str, Any] = {}


class AutoAdCreateRequest(BaseModel):
    """自动广告接口直推赛狐请求。

    ``products`` 与 Bulk 导出用的是同一份结构（parent_sku / product_name /
    assigned_budget / children），只是改成调用赛狐创建接口而不是生成表格。
    """
    shop_id: str
    products: List[Dict[str, Any]]
    settings: Dict[str, Any] = {}


class MovePortfolioRequest(BaseModel):
    """把一批父 SKU 的**已开启**广告活动移动到指定广告组合（v2.14）。

    只处理 ``state == enabled`` 的活动 —— 暂停 / 归档的不动，
    这是用户的明确要求（暂停的活动移过去没有意义，还会污染组合）。
    """
    shop_id: str
    parent_skus: List[str] = []
    portfolio_id: str = ""


class PortfolioRenamePreviewRequest(BaseModel):
    """广告组合客单价排名 + 批量改名的预览请求（v2.26）。

    ``include_paused`` 默认 False —— 只处理已开启的活动；归档活动无论怎么传
    都会被后端强制排除。
    """
    shop_id: str
    portfolio_ids: List[str] = []
    include_paused: bool = False
    keep_old_date: bool = False    # True = 原名里已有 8 位日期时保留它


class PortfolioRenameApplyRequest(BaseModel):
    """执行改名。前端按 20 条一批提交，``batch_id`` 让同一轮的日志能串起来。"""
    shop_id: str
    batch_id: str = ""
    items: List[Dict[str, Any]] = []


class DictEntry(BaseModel):
    ja: str
    zh: str

class RematchItem(BaseModel):
    key: str = ""
    parent_sku: str = ""
    raw_name: str = ""


class RematchRequest(BaseModel):
    items: List[RematchItem] = []


class CookieUpdateRequest(BaseModel):
    """Cookie 更新请求。"""
    cookie_str: str
    merge: bool = True   # 与已有 Cookie 合并，避免只粘贴一部分时冲掉登录态
    account_id: str = "" # 空 = 按登录态指纹自动归属（同一账号只更新不新增）
    label: str = ""      # 账号备注名，如「账号A / 备用账号」


class AccountCreateRequest(BaseModel):
    """新增赛狐账号（粘贴该账号的 Cookie）。"""
    cookie_str: str
    label: str = ""
    merge: bool = True


class AccountRenameRequest(BaseModel):
    """重命名账号备注。"""
    label: str


class AccountLoginRequest(BaseModel):
    """用赛狐账号密码登录（图形验证码人工输入）。"""
    username: str = ""
    password: str = ""
    label: str = ""
    account_id: str = ""      # 指定更新已有账号；空 = 按账号名 / Cookie 指纹匹配
    remember: bool = True     # 记住账号密码（存 SELLFOX_HOME/config，不进 Git）
    timeout: int = 300        # 等待人工完成验证码的秒数
    force_login: bool = False  # 强制重登：先清掉该账号 profile 里的旧 Cookie


class ShopRegisterRequest(BaseModel):
    """注册店铺请求。"""
    shop_id: str
    shop_name: str = ""
    marketplace: str = "A1VC38T7YXB528"


class ShopAliasRequest(BaseModel):
    """店铺自定义名请求（v2.8）。传空串恢复赛狐原名。"""
    alias: str = ""


class SyncTriggerRequest(BaseModel):
    """手动触发同步请求。"""
    shop_id: str = ""
    target_date: str = ""
    days: int = 1        # 搜索词回补天数（1 = 仅昨天）
    account_id: str = "" # 空 = 当前激活账号
    # v2.6：按「用户所选起止日期」同步（手动广告页的查询并同步用它）
    start_date: str = ""
    end_date: str = ""
    # False = 跳过本地已有数据的日期（默认，快）；True = 强制重新拉取覆盖
    force: bool = False


class SyncAllAccountsRequest(BaseModel):
    """全量同步所有赛狐账号。"""
    kind: str = "search"        # search=搜索词双维度 / product=商品 / both=两者
    target_date: str = ""
    days: int = 1
    account_ids: List[str] = []  # 空 = 全部账号


class SyncRangeRequest(BaseModel):
    """按显式日期区间补同步搜索词（含首尾）。"""
    start_date: str             # YYYY-MM-DD
    end_date: str               # YYYY-MM-DD
    account_ids: List[str] = []  # 空 = 全部账号


class SearchTermQueryRequest(BaseModel):
    """搜索词查询请求。"""
    shop_id: str = ""
    start_date: str = ""
    end_date: str = ""
    only_orders: bool = True
    keyword: str = ""
    order_by: str = "ad_orders"
    order_desc: bool = True
    limit: int = 500
    dimension: str = "keyword"   # keyword=用户搜索词 / asin=投放产生 ASIN
    aggregate: bool = True       # 按查询区间汇总成一行（对齐赛狐区间报表）


class AdCopyPreviewRequest(BaseModel):
    """出单复制广告：按店铺 + 下单日期区间拉出单父体及其广告活动。"""

    shop_id: str
    start_date: str = ""
    end_date: str = ""
    refresh: bool = False   # True = 跳过本地快照，去赛狐同步最新状态


# 出单预览落本地 SQLite（v2.23）：同一店铺 / 区间再次打开直接读本地，
# 只有过期或用户点「同步赛狐状态」才重新拉。默认 6 小时，手动同步随时可覆盖。
_AD_COPY_LOCAL_TTL = adcs.DEFAULT_TTL_SECONDS


class AdCopyCreateRequest(BaseModel):
    """出单复制广告：按原活动 ID 重新创建（配置由服务端重新读取，不信任前端）。"""

    shop_id: str
    start_date: str = ""
    end_date: str = ""
    campaign_ids: List[str] = []


class AdCopyAutoAdRequest(BaseModel):
    """出单复制广告：给单个父 SKU 一键开自动广告（v2.24）。

    本质复用「自动广告 → 接口直推」那套链路：一个父体一个自动活动，
    挂该父体全部子体，自动 4 组竞价。这里只把活动名、预算、竞价策略
    等参数开放出来，让用户在出单页面上直接改，不用跳回自动广告页。
    """

    shop_id: str
    parent_sku: str
    start_date: str = ""
    end_date: str = ""
    campaign_name: str = ""
    daily_budget: Any = 100
    strategy: str = "Dynamic bids - down only"   # 默认仅降低；接受 Bulk 文案或赛狐枚举
    default_bid: Any = 25
    bid_close: Any = 25
    bid_loose: Any = 20
    bid_substitutes: Any = 25
    bid_complements: Any = 20
    campaign_site: str = "amazonAll"
    placement_top_pct: Any = 0
    placement_rest_pct: Any = 0
    placement_product_pct: Any = 0
    placement_business_pct: Any = 0
    portfolio_id: str = ""
    include_targeting: bool = True
    include_placement: bool = True


class CategoryAdsSalesSyncRequest(BaseModel):
    """出单驱动 · 手动类目投放：手动更新出单数据。"""

    shop_id: str
    start: str = ""
    end: str = ""


class CategoryAdsSuggestRequest(BaseModel):
    """批量拉建议类目（每个父体挑代表 ASIN 请求赛狐）。"""

    shop_id: str
    parent_skus: List[str] = []
    start: str = ""
    end: str = ""


class CategoryAdsSearchRequest(BaseModel):
    """手动搜索类目（赛狐「分类 → 搜索」）。"""

    shop_id: str
    keyword: str = ""
    page_no: int = 1
    page_size: int = 20


class CategoryAdsCreateRequest(BaseModel):
    """接口直接创建手动类目活动（1 类目 = 1 独立活动）。

    前端逐条提交以实时展示进度；``refresh_index=True`` 时强制重拉
    店铺活动列表做防重校验（第一批传 True，后续批次读内存索引）。
    """

    shop_id: str
    items: List[Dict[str, Any]] = []
    portfolio_id: str = ""
    strategy: str = "legacyForSales"
    refresh_index: bool = False


class CategoryAdsExportRequest(BaseModel):
    """导出类目投放 Bulk Excel。"""

    campaigns: List[Dict[str, Any]] = []
    settings: Dict[str, Any] = {}


class CategoryAdsRefreshAdsRequest(BaseModel):
    """强制刷新店铺广告状态 + 活动名索引。"""

    shop_id: str
    refresh: bool = True


# ===========================================================================
# 页面与健康检查
# ===========================================================================
@app.get("/")
def read_root():
    # 前端是单文件 SPA，每次升级都是直接改 index.html。
    # 不给缓存头的话浏览器会按 Last-Modified 做启发式缓存，改完代码刷新还是旧页面
    # （v2.14 就踩过：服务端已经是新版，用户看到的还是旧表格）。
    # no-cache 不是不缓存，而是每次回源验证；内容没变时走 304，开销可忽略。
    return FileResponse(
        os.path.join(STATIC_DIR, "index.html"),
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "version": __version__,
        "modules": ["auto_ads", "manual_ads", "product_board", "cookie_mgmt", "scheduler"],
        "cookie_valid": sf.has_valid_cookies(),
        "dict_count": len(noun_matcher.dictionary),
        **db.db_stats(),
    }


@app.get("/api/system/paths")
def system_paths():
    """当前数据/配置落在哪（用于确认「项目目录是否已与数据隔离」）。

    只返回路径与体积，不含任何凭据内容。
    """
    from core import paths

    info = paths.describe()
    info["project_dir"] = paths.BASE_DIR
    info["isolated"] = info["home"] != paths.BASE_DIR
    return info


# ===========================================================================
# v1.0 兼容接口：Excel 上传解析 + 自动广告 Bulk 导出
# ===========================================================================
@app.post("/api/analyze")
async def analyze_file(file: UploadFile = File(...)):
    """接收赛狐导出 Excel，按店铺分层返回商品聚合结果与预算建议（v1 兼容）。"""
    try:
        contents = await file.read()
        parsed = parse_sellfox_excel_multi_shop(contents)
        shops = build_shop_payload(parsed, base_budget=100.0)
        if not shops:
            raise ValueError("未从 Excel 中解析出任何有效的商品及店铺数据。")
        return {
            "shops": shops,
            "header_row": parsed.get("header_row", 0),
            "resolved_columns": parsed.get("resolved_columns", {}),
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"解析失败：{exc}") from exc


@app.post("/api/generate")
def generate_file(payload: ExportRequest):
    """根据勾选商品与配置生成自动广告 Bulk Excel 并下载。"""
    buffer = generate_bulk_excel(payload.products, payload.settings)
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=amazon_bulk_ads_auto.xlsx"},
    )


# 亚马逊 Bulk 的「竞价方案」文案 → 赛狐接口的 strategy 枚举
_AUTO_STRATEGY_MAP = {
    "Fixed bid": "manual",                       # 固定竞价
    "Dynamic bids - down only": "legacyForSales",  # 动态竞价-只降低
    "Dynamic bids - up and down": "autoForSales",  # 动态竞价-提高和降低
}


@app.post("/api/auto-ads/create-via-api")
def create_auto_via_api(req: AutoAdCreateRequest):
    """自动广告一键通过赛狐接口创建（与手动广告的「接口直推」同一套链路）。

    一个父体 = 一个自动活动：
    - Campaign：targetingType=auto、每日预算 = 该父体分配预算、竞价方案跟随设置
    - Ad Group：默认竞价 + 该父体下**全部子体**（SKU/ASIN）挂为广告商品
    - 自动 4 组：紧密 / 宽泛 / 同类 / 关联，各自独立竞价

    与 Bulk 导出的口径保持一致，活动名同为 ``父SKU_品名_自动_YYYYMMDD``。
    """
    if not sf.has_valid_cookies():
        raise HTTPException(
            status_code=401,
            detail="赛狐 Cookie 未配置或已过期，请先在「同步与 Cookie 设置」导入登录态",
        )
    if not req.shop_id:
        raise HTTPException(status_code=400, detail="请先选择店铺")

    settings = req.settings or {}
    strategy = _AUTO_STRATEGY_MAP.get(
        str(settings.get("bidding_strategy") or "Dynamic bids - down only"), "manual"
    )
    default_bid = settings.get("default_bid", 25)
    portfolio_id = settings.get("portfolio_id") or ""
    include_targeting = bool(settings.get("include_targeting", True))
    include_placement = bool(settings.get("include_placement", True))

    # 广告活动站点（亚马逊后台的「站点」三选一）：
    #   amazonAll      亚马逊及其他网站（站内 + 站外精选网站/App）
    #   amazonBusiness 亚马逊企业购（只触达 B2B 企业采购客户）
    #   amazonHaul     亚马逊 Haul（低价商城）
    campaign_site = str(settings.get("campaign_site") or "amazonAll").strip()
    if campaign_site not in ("amazonAll", "amazonBusiness", "amazonHaul"):
        campaign_site = "amazonAll"
    is_business = campaign_site == "amazonBusiness"
    is_haul = campaign_site == "amazonHaul"
    # 企业购 / Haul 都不走三个普通广告位
    use_normal_placements = not (is_business or is_haul)

    def _raw(key: str, item: Optional[Dict[str, Any]] = None) -> Any:
        """取配置值：父体级覆盖优先，未填（None / 空串）则回落顶部统一设置。

        v2.10：4 组竞价与广告位溢价支持逐个父体单独设置，前端留空即「跟随顶部」。
        """
        if item:
            val = item.get(key)
            if val is not None and val != "":
                return val
        return settings.get(key)

    def _pct(key: str, item: Optional[Dict[str, Any]] = None,
             force: bool = False) -> Optional[str]:
        """广告位溢价：0 视为不做加成（与 Bulk 一致，不提交该字段）。

        ``force=True`` 用于企业购广告位 —— 企业购活动只有这一个广告位，
        不跟着「生成广告位加成行」开关走，否则用户填了溢价却不生效。
        """
        if not include_placement and not force:
            return None
        try:
            val = int(float(_raw(key, item) or 0))
        except (TypeError, ValueError):
            return None
        return str(val) if val > 0 else None

    # include_targeting=False 时，4 组竞价留空 → 继承广告组默认竞价
    def _bid(key: str, fallback: Any, item: Optional[Dict[str, Any]] = None) -> str:
        if not include_targeting:
            return ""
        val = _raw(key, item)
        return str(fallback if val is None or val == "" else val)

    today_str = datetime.datetime.now().strftime("%Y%m%d")
    results: List[Dict[str, Any]] = []

    for seq, item in enumerate(req.products, 1):
        parent_sku = str(item.get("parent_sku") or "").strip()
        prod_name = str(item.get("product_name") or "商品").strip() or "商品"
        # 出单复制广告里「一键开自动广告」允许自定义活动名，其余调用方不传则沿用旧口径
        campaign_name = (str(item.get("campaign_name") or "").strip()
                         or f"{parent_sku}_{prod_name}_自动_{today_str}")
        try:
            children = item.get("children") or []
            products = [
                {
                    "sku": c.get("msku") or c.get("sku") or "",
                    "asin": c.get("asin") or "",
                }
                for c in children
                if (c.get("msku") or c.get("sku") or c.get("asin"))
            ]
            if not products:
                results.append({
                    "campaign_name": campaign_name,
                    "parent_sku": parent_sku,
                    "success": False,
                    "errors": ["该父体没有可投放的子体（缺 MSKU / ASIN）"],
                })
                continue

            budget = item.get(
                "assigned_budget",
                item.get("custom_budget", item.get("suggested_budget", 100)),
            )
            payload = sf.build_auto_ad_payload(
                shop_id=req.shop_id,
                campaign_name=campaign_name,
                daily_budget=str(budget or 100),
                portfolio_id=portfolio_id,
                strategy=strategy,
                default_bid=str(default_bid),
                bid_close=_bid("bid_close", 25, item),
                bid_loose=_bid("bid_loose", 20, item),
                bid_sub=_bid("bid_substitutes", 25, item),
                bid_comp=_bid("bid_complements", 20, item),
                products=products,
                placement_top=_pct("placement_top_pct", item) if use_normal_placements else None,
                placement_rest_of_search=(
                    _pct("placement_rest_pct", item) if use_normal_placements else None
                ),
                placement_product_page=(
                    _pct("placement_product_pct", item) if use_normal_placements else None
                ),
                campaign_site=campaign_site,
                placement_business=(
                    _pct("placement_business_pct", item, force=True) if is_business else None
                ),
            )
            resp = sf.create_sp_ad(payload)
            check = sf.check_create_result(resp)
            results.append({
                "campaign_name": campaign_name,
                "parent_sku": parent_sku,
                "product_count": len(products),
                "budget": budget,
                **check,
            })
        except Exception as exc:  # noqa: BLE001 - 单个失败不影响其余商品
            results.append({
                "campaign_name": campaign_name,
                "parent_sku": parent_sku,
                "success": False,
                "errors": [str(exc)],
            })

    ok = sum(1 for r in results if r.get("success"))
    return {
        "ok": True,
        "shop_id": req.shop_id,
        "summary": {"total": len(results), "success": ok, "failed": len(results) - ok},
        "results": results,
    }


# ===========================================================================
# v2.0 店铺管理
# ===========================================================================
@app.get("/api/shops")
def get_shops():
    """获取所有已注册店铺（带所属账号，便于前端按账号分组）。"""
    return {
        "shops": db.list_shops(),
        "accounts": sf.list_accounts(),
        "active_account": sf.active_account_id(),
    }


@app.post("/api/shops/register")
def register_shop(req: ShopRegisterRequest):
    """注册/更新一个店铺。"""
    db.upsert_shop(req.shop_id, req.shop_name, req.marketplace)
    return {"ok": True, "shop": db.get_shop(req.shop_id)}


@app.post("/api/shops/{shop_id}/alias")
def rename_shop(shop_id: str, req: ShopAliasRequest):
    """给店铺起名 / 改名（v2.8）。

    名字只影响本地显示与下拉排序，不改赛狐那边的真实店铺名，
    也不影响同步与投放（内部一律用 shop_id）。
    """
    shop = db.get_shop(shop_id)
    if not shop:
        raise HTTPException(404, f"店铺不存在：{shop_id}")
    db.set_shop_alias(shop_id, req.alias)
    return {"ok": True, "shop": db.get_shop(shop_id)}


@app.post("/api/shops/discover")
def discover_shops(account_id: str = ""):
    """自动发现指定账号（默认当前激活账号）下的全部店铺并写入本地库。

    赛狐没有独立的店铺列表接口，改为从广告活动接口返回行的
    ``shopId`` / ``shopName`` 反推；再用商品接口兜底补充。
    """
    if account_id:
        if not sf.get_account(account_id):
            raise HTTPException(status_code=404, detail="账号不存在")
        with sf.use_account(account_id):
            if not sf.has_valid_cookies():
                raise HTTPException(status_code=401, detail="该账号 Cookie 未配置或已失效")
            found = sync_service.discover_and_register_shops(account_id)
    else:
        if not sf.has_valid_cookies():
            raise HTTPException(status_code=401, detail="Cookie 未配置，请先导入赛狐登录态")
        found = sync_service.discover_and_register_shops()

    invalidate_shop_access_cache()
    return {
        "ok": True,
        "count": len(found),
        "discovered": found,
        "shops": db.list_shops(),
        "accounts": sf.list_accounts(),
    }


# ===========================================================================
# v2.0 Cookie 管理
# ===========================================================================
@app.get("/api/cookie/status")
def cookie_status():
    """检查 Cookie 状态（含多账号摘要）。"""
    accounts = sf.list_accounts()
    return {
        "valid": sf.has_valid_cookies(),
        "cookie_count": len(sf.load_cookies()),
        "active_account": sf.active_account_id(),
        "account_count": len(accounts),
        "accounts": accounts,
    }


# ===========================================================================
# v2.27 登录态巡检（多账号并行保活 + 失效预警）
# ===========================================================================
@app.get("/api/cookie/keepalive")
def cookie_keepalive_status():
    """巡检状态：开关、间隔、下次时间、每个账号最近一次结果与连续正常时长。"""
    return ka.status()


@app.post("/api/cookie/keepalive/run")
def cookie_keepalive_run():
    """立即巡检一轮（并行探测全部账号），并把结果写回账号池。"""
    return ka.run_once()


@app.post("/api/cookie/keepalive/config")
def cookie_keepalive_config(
    interval_minutes: Optional[int] = None,
    enabled: Optional[bool] = None,
):
    """改巡检间隔（5~1440 分钟）或开关。"""
    return ka.configure(interval_minutes=interval_minutes, enabled=enabled)


# discover_shops() 要翻活动列表，实测一次 12~14 秒；前端首屏和每次切 Tab
# 都重新探测会太慢，这里做 5 分钟内存缓存。Cookie 一变更立即失效。
_SHOP_ACCESS_CACHE: Dict[str, Any] = {"ts": 0.0, "payload": None}
_SHOP_ACCESS_TTL = 300


def invalidate_shop_access_cache() -> None:
    """Cookie 或店铺清单变更后调用，避免账号提示停留在旧结果。"""
    _SHOP_ACCESS_CACHE["ts"] = 0.0
    _SHOP_ACCESS_CACHE["payload"] = None


@app.get("/api/cookie/shop-access")
def cookie_shop_access(force: bool = False):
    """探测当前 Cookie 实际能访问的店铺，并与本地已注册店铺对比。

    赛狐一个账号只对应一批店铺；如果用户把另一个账号的 Cookie 粘进来，
    同步会静默拉到完全不相干的数据（或报「没有店铺访问权限」）。
    这个接口让前端能直接把账号串号问题显示出来。
    """
    cached = _SHOP_ACCESS_CACHE["payload"]
    if (not force and cached
            and time.time() - _SHOP_ACCESS_CACHE["ts"] < _SHOP_ACCESS_TTL):
        return {**cached, "cached": True}

    today = datetime.date.today()
    try:
        found = sf.discover_shops(
            (today - datetime.timedelta(days=7)).strftime("%Y-%m-%d"),
            (today - datetime.timedelta(days=1)).strftime("%Y-%m-%d"),
        )
    except Exception as exc:
        # 失败结果不缓存，下次还能重试
        return {"ok": False, "error": str(exc), "accessible": [], "missing": []}
    accessible = [
        {"shop_id": str(x["shop_id"]), "shop_name": x["shop_name"]} for x in found
    ]
    ids = {x["shop_id"] for x in accessible}
    missing = [
        {"shop_id": str(s["shop_id"]), "shop_name": s["shop_name"]}
        for s in db.list_shops() if str(s["shop_id"]) not in ids
    ]
    payload = {
        "ok": True,
        "accessible": accessible,
        "missing": missing,
        "cookie_count": len(sf.load_cookies()),
    }
    _SHOP_ACCESS_CACHE["payload"] = payload
    _SHOP_ACCESS_CACHE["ts"] = time.time()
    return {**payload, "cached": False}


@app.post("/api/cookie/update")
def cookie_update(req: CookieUpdateRequest):
    """手动粘贴 Cookie 更新登录态。

    兼容纯 cookie 串 / 带 ``Cookie:`` 前缀 / 整段 Request Headers /
    Copy as cURL / document.cookie / JSON 对象 / JSON 数组。
    """
    parsed = sf.parse_cookie_input(req.cookie_str)
    if not parsed:
        raise HTTPException(
            status_code=400,
            detail="没有解析到任何 Cookie。请在开发者工具的「网络 → 标头 → 请求标头」里复制 cookie 那一行的值。",
        )
    info = sf.add_account(
        req.cookie_str, label=req.label,
        account_id=req.account_id, merge=req.merge,
    )
    if not info:
        raise HTTPException(status_code=400, detail="Cookie 解析失败，未能保存账号")
    invalidate_shop_access_cache()   # 换账号后必须重新探测
    return {
        "ok": True,
        "parsed": len(parsed),
        "cookie_count": info["cookie_count"],
        "has_login": info["has_login"],
        "valid": info["valid"],
        "account": info,
        "account_count": len(sf.list_accounts()),
    }


# ===========================================================================
# v2.4 多赛狐账号管理
# ===========================================================================
@app.get("/api/accounts")
def list_accounts():
    """列出全部赛狐账号（不含 Cookie 明文）。"""
    accounts = sf.list_accounts()
    return {
        "accounts": accounts,
        "active": sf.active_account_id(),
        "count": len(accounts),
    }


@app.post("/api/accounts")
def create_account(req: AccountCreateRequest):
    """新增一个赛狐账号。

    同一账号重复添加只会更新 Cookie，不会产生重复记录（按登录态指纹识别）。
    添加后立即探测该账号能访问的店铺，方便确认粘对了没有。
    """
    if not sf.parse_cookie_input(req.cookie_str):
        raise HTTPException(
            status_code=400,
            detail="没有解析到任何 Cookie。请复制赛狐页面「网络 → 请求标头 → cookie」的整行值。",
        )
    info = sf.add_account(
        req.cookie_str, label=req.label, merge=req.merge
    )
    if not info:
        raise HTTPException(status_code=400, detail="Cookie 保存失败")

    probe_error = ""
    try:
        with sf.use_account(info["id"]):
            found = sync_service.discover_and_register_shops(info["id"])
        info = next(
            (a for a in sf.list_accounts() if a["id"] == info["id"]), info
        )
        info["probe_shops"] = len(found)
    except Exception as exc:  # noqa: BLE001 - 探测失败不影响账号已保存
        probe_error = str(exc)

    invalidate_shop_access_cache()
    return {
        "ok": True,
        "account": info,
        "probe_error": probe_error,
        "accounts": sf.list_accounts(),
    }


@app.post("/api/accounts/{account_id}/activate")
def activate_account(account_id: str):
    """切换当前使用的账号（影响单店同步 / 手动查询 / 创建广告）。"""
    if not sf.set_active_account(account_id):
        raise HTTPException(status_code=404, detail="账号不存在")
    invalidate_shop_access_cache()
    return {"ok": True, "active": account_id}


@app.patch("/api/accounts/{account_id}")
def rename_account(account_id: str, req: AccountRenameRequest):
    """修改账号备注名。"""
    if not sf.rename_account(account_id, req.label):
        raise HTTPException(status_code=404, detail="账号不存在")
    return {"ok": True, "accounts": sf.list_accounts()}


@app.delete("/api/accounts/{account_id}")
def remove_account(account_id: str):
    """删除账号（只删本地登录态，不影响赛狐后台）。"""
    if not sf.delete_account(account_id):
        raise HTTPException(status_code=404, detail="账号不存在")
    invalidate_shop_access_cache()
    return {"ok": True, "accounts": sf.list_accounts()}


@app.post("/api/accounts/{account_id}/probe")
def probe_account(account_id: str):
    """重新探测某账号能访问的店铺（换绑店铺 / 权限变更后用）。"""
    if not sf.get_account(account_id):
        raise HTTPException(status_code=404, detail="账号不存在")
    try:
        with sf.use_account(account_id):
            found = sync_service.discover_and_register_shops(account_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"探测失败：{exc}") from exc
    invalidate_shop_access_cache()
    return {
        "ok": True,
        "count": len(found),
        "discovered": found,
        "accounts": sf.list_accounts(),
    }


# ---------------------------------------------------------------------------
# v2.6 半自动登录：账号密码 + 人工输入图形验证码
#   赛狐登录页强制图形验证码，纯接口登录走不通。这里用真实浏览器完成登录，
#   成功后自动把 Cookie 写进账号池，省掉手工复制 Cookie。
# ---------------------------------------------------------------------------
_LOGIN: Dict[str, Any] = {
    "running": False,
    "stage": "",
    "message": "",
    "username": "",
    "label": "",
    "account": None,
    "shops": 0,
    "error": "",
    "probe_error": "",
    "started_at": "",
    "finished_at": "",
    "cancel": False,
}


def _run_account_login(req: "AccountLoginRequest") -> None:
    def on_stage(stage: str, message: str) -> None:
        _LOGIN["stage"] = stage
        _LOGIN["message"] = message

    try:
        res = sf.login_and_capture(
            req.username,
            req.password,
            label=req.label,
            account_id=req.account_id,
            timeout=req.timeout,
            on_stage=on_stage,
            should_cancel=lambda: bool(_LOGIN.get("cancel")),
            force_login=req.force_login,
        )
        if not res.get("ok"):
            _LOGIN["error"] = res.get("error") or "登录失败"
            return

        acc = res.get("account") or {}
        _LOGIN["account"] = acc

        if req.remember:
            pwd = req.password or sf.get_saved_password(req.username)
            sf.remember_credentials(req.username, pwd, req.label or req.username)

        # 登录成功后顺手探测店铺，省一次点击
        if acc.get("id"):
            _LOGIN["stage"] = "probing"
            _LOGIN["message"] = "正在探测该账号可访问的店铺…"
            try:
                with sf.use_account(acc["id"]):
                    found = sync_service.discover_and_register_shops(acc["id"])
                _LOGIN["shops"] = len(found)
                _LOGIN["account"] = next(
                    (a for a in sf.list_accounts() if a["id"] == acc["id"]), acc
                )
            except Exception as exc:  # noqa: BLE001 - 探测失败不影响登录结果
                _LOGIN["probe_error"] = str(exc)

        invalidate_shop_access_cache()
    except Exception as exc:  # noqa: BLE001 - 后台线程不能抛异常
        _LOGIN["error"] = str(exc)
    finally:
        _LOGIN["running"] = False
        _LOGIN["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")


@app.post("/api/accounts/login")
def accounts_login(req: AccountLoginRequest):
    """启动半自动登录：会弹出一个 Chrome 窗口，请在里面输入图形验证码。"""
    if _LOGIN["running"]:
        return {"ok": False, "message": "已有登录任务在进行，请先完成或取消"}
    _LOGIN.update({
        "running": True, "stage": "opening", "message": "正在启动浏览器…",
        "username": req.username, "label": req.label,
        "account": None, "shops": 0, "error": "", "probe_error": "",
        "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "finished_at": "", "cancel": False,
    })
    threading.Thread(target=_run_account_login, args=(req,), daemon=True).start()
    return {
        "ok": True,
        "message": "浏览器正在打开，请在窗口里完成验证码后点「登录」",
    }


@app.get("/api/accounts/login/status")
def accounts_login_status():
    """查询半自动登录进度。"""
    data = {k: v for k, v in _LOGIN.items() if k != "cancel"}
    return data


@app.post("/api/accounts/login/cancel")
def accounts_login_cancel():
    """取消正在进行的登录。"""
    if not _LOGIN["running"]:
        return {"ok": False, "message": "当前没有进行中的登录"}
    _LOGIN["cancel"] = True
    return {"ok": True, "message": "已请求取消"}


@app.get("/api/accounts/credentials")
def list_account_credentials():
    """已记住的账号列表（不返回密码）。"""
    return {"ok": True, "credentials": sf.list_saved_credentials()}


@app.delete("/api/accounts/credentials/{username}")
def delete_account_credential(username: str):
    """忘掉某个账号的密码。"""
    sf.remember_credentials(username, "", "")
    return {"ok": True, "credentials": sf.list_saved_credentials()}


@app.post("/api/cookie/grab")
def cookie_grab():
    """通过 Playwright CDP 自动从浏览器抓取 Cookie。

    前提：Chrome 带 --remote-debugging-port=9222 启动且已登录赛狐。
    """
    try:
        cookies = sf.grab_cookies_via_cdp()
        invalidate_shop_access_cache()
        return {"ok": True, "cookie_count": len(cookies), "valid": True}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ===========================================================================
# v2.0 自动广告模块：商品库从本地数据库读取
# ===========================================================================
@app.get("/api/products/{shop_id}")
def get_products(shop_id: str):
    """获取指定店铺的全部商品（从本地 SQLite，毫秒级响应）。"""
    products = db.get_products_grouped_by_parent(shop_id)
    count = db.count_products(shop_id)
    shop = db.get_shop(shop_id)
    return {
        "shop_id": shop_id,
        "shop_name": shop["shop_name"] if shop else "",
        "total_products": count,
        "total_parents": len(products),
        "products": products,
    }


@app.get("/api/products/{shop_id}/payload")
def get_products_payload(shop_id: str, base_budget: float = 100.0):
    """把本地库商品转换成与「Excel 解析」完全一致的结构。

    自动广告工作台（v10）直接消费 ``shops`` 这个结构：
    ``{店铺名: {median_price, total_parents, products:[{parent_sku, product_name,
    raw_name, image_url, child_count, avg_price, median_ratio,
    suggested_budget, children, prices}]}}``

    复用 ``build_shop_payload``，保证「中位数客单价 / 均价 / 中位数比率 /
    建议预算」等计算口径与 Excel 路径 100% 一致。
    """
    rows = db.get_products_by_shop(shop_id)
    if not rows:
        return {"shops": {}, "shop_id": shop_id, "shop_name": "", "total_parents": 0}

    shop = db.get_shop(shop_id)
    shop_name = (shop["shop_name"] if shop else "") or shop_id

    groups: Dict[str, Dict[str, Any]] = {}
    all_prices: List[float] = []

    for r in rows:
        pkey = str(r.get("parent_sku") or r.get("asin") or "").strip()
        if not pkey:
            continue
        price = float(r.get("price") or 0)
        if price > 0:
            all_prices.append(price)

        g = groups.setdefault(
            pkey,
            {
                "parent_sku": pkey,
                "clean_name": r.get("clean_zh_name") or "商品",
                "raw_name": r.get("raw_title") or "",
                "image_url": r.get("image_url") or "",
                "children": [],
                "prices": [],
            },
        )
        g["children"].append(
            {
                "msku": r.get("msku") or r.get("sku") or "",
                "asin": r.get("asin") or "",
                "price": price,
            }
        )
        if price > 0:
            g["prices"].append(price)
        # 补图 / 补更干净的品名
        if not g["image_url"] and r.get("image_url"):
            g["image_url"] = r["image_url"]
        raw = r.get("raw_title") or ""
        if raw and (not g["raw_name"] or len(raw) < len(g["raw_name"])):
            g["raw_name"] = raw

    parsed = {"shops": {shop_name: {"groups": groups, "all_prices": all_prices}}}
    shops = build_shop_payload(parsed, base_budget=base_budget)

    return {
        "shops": shops,
        "shop_id": shop_id,
        "shop_name": shop_name,
        "total_parents": len(groups),
    }


@app.post("/api/sync/products")
def trigger_product_sync(req: SyncTriggerRequest):
    """手动触发商品增量同步。

    从赛狐 API 拉取全店在线商品，已存在的跳过，仅入库新上架商品。
    """
    try:
        if req.shop_id:
            shop = db.get_shop(req.shop_id)
            shop_name = shop["shop_name"] if shop else ""
            if req.account_id:
                with sf.use_account(req.account_id):
                    result = sync_service.sync_products_for_shop(
                        req.shop_id, shop_name
                    )
            else:
                result = sync_service.sync_products_for_shop(req.shop_id, shop_name)
        else:
            result = sync_service.sync_products_all_shops(req.account_id or "")
        return {"ok": True, "results": result if isinstance(result, list) else [result]}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"同步失败：{exc}")


# ===========================================================================
# 父 SKU 广告开启状态（v2.7）
# ===========================================================================
# 自动广告工作台要回答一个问题：「这个父体是不是已经开过广告了？」
# 数据来自赛狐：活动列表（state）+ 活动下广告商品（sku）。判定逻辑在
# core/ad_coverage.py，这里只负责取数 + 缓存。
_AD_COVERAGE_CACHE: Dict[str, Dict[str, Any]] = {}
_AD_COVERAGE_TTL = 600          # 10 分钟
_AD_COVERAGE_LOCK = threading.Lock()
#: 磁盘快照有效期（程序重启后不用再等一分钟，但也不能太旧）
_COV_DISK_TTL = 1800            # 30 分钟


@app.get("/api/shops/{shop_id}/ad-coverage")
def get_ad_coverage(shop_id: str, refresh: int = 0, days: int = 60):
    """返回该店铺每个父 SKU 的广告开启状态（已开启 / 已暂停 / 未开启）。

    - ``refresh=1`` 强制重新拉取赛狐数据
    - 结果缓存 10 分钟，避免每次切店铺都打接口
    - 拉取失败时返回 ``ok=false``，前端显示「未知」而不是误判成「未开启」
    """
    payload, cached = _load_coverage(shop_id, days=days, refresh=bool(refresh))
    return {**payload, "cached": cached}


def _cov_disk_path(shop_id: str) -> str:
    return os.path.join(paths.DATA_DIR, "cache", f"ad_coverage_{shop_id}.json")


def _cov_disk_get(shop_id: str) -> Dict[str, Any]:
    """读磁盘上的广告状态快照（重启后不用再等一分钟）。

    只保留 30 分钟：这份数据会决定「哪些品该关广告」，放太久会误判 ——
    用户在赛狐后台手动暂停后，表格还显示在跑。
    """
    path = _cov_disk_path(shop_id)
    try:
        if not os.path.exists(path):
            return {}
        if time.time() - os.path.getmtime(path) > _COV_DISK_TTL:
            return {}
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("ok") and data.get("coverage"):
            return data
    except Exception:  # noqa: BLE001 - 快照坏了就当没有，重新拉
        return {}
    return {}


def _cov_disk_put(shop_id: str, payload: Dict[str, Any]) -> None:
    try:
        path = _cov_disk_path(shop_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - 写不进去不影响主流程
        pass


def _load_coverage(shop_id: str, days: int = 60, refresh: bool = False):
    """取店铺的父 SKU 广告状态，带 10 分钟内存缓存 + 30 分钟磁盘快照。

    返回 ``(payload, cached)``。移动广告组合也要用它拿「已开启活动 ID」，
    所以抽成独立函数，两个接口共用同一份缓存。

    磁盘快照是给「关掉程序再打开」准备的：成熟店铺拉一次全店活动要一分钟，
    用户不可能每次开软件都等一遍。
    """
    now = time.time()
    with _AD_COVERAGE_LOCK:
        cached = _AD_COVERAGE_CACHE.get(shop_id)
    if cached and not refresh and now - cached["ts"] < _AD_COVERAGE_TTL:
        return cached["data"], True

    if not refresh:
        disk = _cov_disk_get(shop_id)
        if disk:
            with _AD_COVERAGE_LOCK:
                _AD_COVERAGE_CACHE[shop_id] = {"ts": now, "data": disk}
            return disk, True

    parents = db.get_parent_sku_map(shop_id)
    if not parents:
        return {
            "ok": False,
            "error": "本地库暂无该店铺商品，请先同步商品后再判断广告状态",
            "shop_id": shop_id,
            "coverage": {},
        }, False
    if not sf.has_valid_cookies():
        return {
            "ok": False,
            "error": "赛狐 Cookie 未配置或已过期，无法读取广告状态",
            "shop_id": shop_id,
            "coverage": {},
        }, False

    try:
        shop = db.get_shop(shop_id) or {}
        acc_id = shop.get("account_id") or ""
        ctx = sf.use_account(acc_id) if acc_id else contextlib.nullcontext()
        with ctx:
            data = ad_coverage.fetch_coverage(
                shop_id, parents, days=max(7, min(int(days or 60), 180))
            )
    except Exception as exc:  # noqa: BLE001 - 失败要降级成「未知」
        return {
            "ok": False,
            "error": f"读取赛狐广告数据失败：{exc}",
            "shop_id": shop_id,
            "coverage": {},
        }, False

    payload = {"ok": True, "generated_at": datetime.datetime.now().isoformat(timespec="seconds"), **data}
    with _AD_COVERAGE_LOCK:
        _AD_COVERAGE_CACHE[shop_id] = {"ts": now, "data": payload}
    _cov_disk_put(shop_id, payload)
    return payload, False


# ===========================================================================
# 广告组合：列表 + 把已开启的活动移进去（v2.14）
# ===========================================================================
# 用户筛出「零出单还在烧钱」的父 SKU 之后，下一步是把它们的广告归到一个
# 专门的组合里集中处理。只移动 state=enabled 的活动，暂停 / 归档不动。
_PORTFOLIO_CACHE: Dict[str, Dict[str, Any]] = {}
_PORTFOLIO_TTL = 600            # 10 分钟
_PORTFOLIO_LOCK = threading.Lock()


def _portfolio_list(shop_id: str, refresh: bool = False) -> List[Dict[str, str]]:
    """读该店铺的广告组合列表（走同一份内存缓存，v2.26）。

    ``GET /api/shops/{shop_id}/portfolios`` 和「组合改名」共用这个缓存，
    切页 / 重算预览不会反复打接口。
    """
    from core import portfolio as pf

    now = time.time()
    with _PORTFOLIO_LOCK:
        cached = _PORTFOLIO_CACHE.get(shop_id)
    if cached and not refresh and now - cached["ts"] < _PORTFOLIO_TTL:
        return cached["data"]

    items = pf.list_portfolios(shop_id)
    with _PORTFOLIO_LOCK:
        _PORTFOLIO_CACHE[shop_id] = {"ts": now, "data": items}
    return items


# ===========================================================================
# 产品总览（v2.25）
# ===========================================================================
# 一个父体一行：基础资料来自本地 products 表（零请求），经营数据复用
# core.product_sales 的报表 + 订单取数（一次拿全店，不是逐个商品抓）。
class ProductBoardSuggestBidsRequest(BaseModel):
    """产品总览「开自动广告」：批量取父体近一年历史平均竞价（v2.30）。"""

    shop_id: str
    parent_skus: List[str] = []
    refresh: bool = False


class ProductBoardCostRequest(BaseModel):
    """表格里直接填「单件成本」，用于算毛利。"""

    shop_id: str
    parent_sku: str
    unit_cost: float = 0


class ProductBoardPauseRequest(BaseModel):
    """批量暂停广告。

    两种粒度：
    - ``campaign_ids``：**活动级**，精确暂停勾选的那几条活动（展开行里勾的）
    - ``parent_skus``：**父体级**，把这个父体下所有已开启活动都暂停

    两者可以同时传，按活动去重。``campaign_ids`` 是**亚马逊 campaignId**
    （15 位），暂停接口只认这个。
    """

    shop_id: str
    parent_skus: List[str] = []
    campaign_ids: List[str] = []
    state: str = "paused"
    dry_run: bool = False


class ProductBoardCopyRequest(BaseModel):
    """批量复制广告。

    - ``campaign_ids``：**活动级**，复制勾选的那几条（亚马逊 campaignId）
    - ``parent_skus``：**父体级**，每个父体挑花费最高的 ``max_per_parent`` 条
    """

    shop_id: str
    parent_skus: List[str] = []
    campaign_ids: List[str] = []
    start_date: str = ""
    end_date: str = ""
    max_per_parent: int = 1
    dry_run: bool = False          # True = 只返回将要创建的活动，不真的建


@app.get("/api/product-board/periods")
def product_board_periods():
    """时间预设清单（前端下拉直接用，避免两边各写一份）。"""
    from core import product_board as pb

    return {"ok": True, "periods": pb.PRESETS, "max_days": pb.MAX_SPAN_DAYS}


@app.get("/api/product-board/rows")
def product_board_rows(
    shop_id: str,
    preset: str = "last30",
    start: str = "",
    end: str = "",
    refresh: int = 0,
    coverage: int = 0,
):
    """产品总览表格数据。

    - ``preset``：today / yesterday / last7 / last30 / this_month / last_month
      / last180 / ytd；传了 ``start`` + ``end`` 则以自定义区间为准
    - ``refresh=1``：跳过缓存重新打赛狐
    - ``coverage=1``：顺带读取广告开启状态（慢，成熟店铺 1~2 分钟）

    ``coverage=1`` 走 ``_load_coverage``，和自动广告页共用同一份 10 分钟缓存：
    重复点「读取广告状态」、切走再切回来都不用再等一分多钟。
    """
    from core import product_board as pb

    period = pb.resolve_period(preset, start, end)
    cov = None
    cov_warning = ""
    if coverage:
        payload, _cached = _load_coverage(shop_id, days=60, refresh=bool(refresh))
        if payload.get("ok"):
            cov = payload.get("coverage") or {}
        else:
            # 读不到不是致命错误：经营数据照常返回，只是「广告活动」那列空着
            cov_warning = payload.get("error") or "广告状态读取失败"
    # 活动明细：主表多一列「开启花费」——只算现在开着的活动在本区间的花费。
    # 和「广告活动」列同一份数据源，明细已有本地快照时只是读一次 JSON。
    details = None
    if cov:
        try:
            det = pb.build_all_campaign_details(
                shop_id, period["start"], period["end"],
                refresh=bool(refresh), coverage=cov,
            )
            if det.get("ok"):
                details = det.get("by_parent") or {}
            else:
                cov_warning = cov_warning or (det.get("error") or "活动明细读取失败")
        except Exception as exc:  # noqa: BLE001 - 明细读不到不影响主表
            cov_warning = cov_warning or f"活动明细读取失败：{exc}"
    data = pb.load_board(
        shop_id,
        period["start"],
        period["end"],
        refresh=bool(refresh),
        with_coverage=bool(coverage) and cov is None,
        coverage=cov,
        campaign_details=details,
    )
    if cov_warning:
        data.setdefault("warnings", []).append(cov_warning)
    return {**data, "period": period}


@app.get("/api/product-board/campaigns")
def product_board_campaigns(
    shop_id: str,
    parent_sku: str,
    start: str = "",
    end: str = "",
    refresh: int = 0,
):
    """展开某个父体时，返回它名下的全部广告活动（含花费、状态、配置）。

    数据来源和「出单复制广告」完全一致：全店活动 → 按活动名归父体 →
    补广告商品 / 搜索词得到完整配置。区别只是这里不要求父体出单。
    """
    from core import product_board as pb

    period = pb.resolve_period("last30", start, end)
    data = pb.load_parent_campaigns(
        shop_id, parent_sku, period["start"], period["end"], refresh=bool(refresh)
    )
    return {**data, "range": {"start": period["start"], "end": period["end"]}}


@app.post("/api/product-board/suggest-bids")
def product_board_suggest_bids(req: ProductBoardSuggestBidsRequest):
    """产品总览「开自动广告」：取父体近一年有花费自动广告的平均竞价（v2.30）。

    口径：同店铺该父体名下自动广告（含暂停 / 归档）、近一年、花费为 0 剔除；
    每条活动取「广告组默认竞价 + 4 组竞价」有效值一起平均。
    没有历史竞价时 ``has_history=False``，前端标红要求手动填写，不会自动开。
    """
    from core import bid_history

    shop_id = str(req.shop_id or "").strip()
    if not shop_id:
        raise HTTPException(status_code=400, detail="请先选择店铺")
    skus = [str(s or "").strip() for s in (req.parent_skus or []) if str(s or "").strip()]
    if not skus:
        raise HTTPException(status_code=400, detail="请先勾选父体")
    if not db.get_shop(shop_id):
        raise HTTPException(status_code=404, detail=f"店铺不存在：{shop_id}")
    if not sf.has_valid_cookies():
        raise HTTPException(
            status_code=401,
            detail="ERP 登录态未配置或已过期，请先重新登录后再试（也可以直接手动填写默认竞价）",
        )
    return bid_history.suggest_default_bids(shop_id, skus, refresh=bool(req.refresh))


@app.post("/api/product-board/cost")
def product_board_save_cost(req: ProductBoardCostRequest):
    """保存单件成本（0 表示清空）。"""
    from core import product_board as pb

    try:
        saved = pb.set_cost(req.shop_id, req.parent_sku, req.unit_cost)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, **saved}


@app.post("/api/product-board/pause-ads")
def product_board_pause_ads(req: ProductBoardPauseRequest):
    """批量关闭选中父体的广告活动（暂停，不归档）。

    只处理**已开启**的活动。父体下没有已开启活动就跳过，不算失败 ——
    用户批量勾选时不可能逐个确认每个品有没有开广告。

    「恢复开启」没做：暂停的活动要重新开，得先确认预算和竞价还是不是
    当初那套，静默恢复容易一下子把预算烧回去。要开新广告请走「复制广告」。
    """
    if not req.parent_skus and not req.campaign_ids:
        raise HTTPException(status_code=400, detail="请至少勾选一条广告活动或一个父 SKU")
    if req.state != "paused":
        raise HTTPException(
            status_code=400,
            detail="这里只支持关闭广告；要恢复暂停的活动请到赛狐后台或复制一条新的",
        )

    targets: List[Dict[str, str]] = []
    skipped: List[Dict[str, str]] = []
    seen: set = set()

    # 1) 活动级：展开行里直接勾的那几条，最精确，也最快（不用读全店广告状态）
    for cid in req.campaign_ids:
        key = str(cid or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        targets.append({"parent_sku": "", "campaign_id": key})

    # 2) 父体级：把整个父体下已开启的活动都算上
    if req.parent_skus:
        payload, _cached = _load_coverage(req.shop_id, days=60, refresh=False)
        if not payload.get("ok"):
            raise HTTPException(
                status_code=400,
                detail=payload.get("error") or "读取广告状态失败，无法批量操作",
            )
        coverage = payload.get("coverage") or {}
        for sku in dict.fromkeys(str(s or "").strip() for s in req.parent_skus):
            if not sku:
                continue
            cov = coverage.get(sku) or {}
            cids = cov.get("enabled_campaign_ids") or []
            if not cids:
                skipped.append({"parent_sku": sku, "reason": "没有已开启的广告活动"})
                continue
            for cid in cids:
                key = str(cid or "").strip()
                if not key or key in seen:
                    continue
                seen.add(key)
                targets.append({"parent_sku": sku, "campaign_id": key})

    if req.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "state": "paused",
            "campaigns": len(targets),
            "parents": len({t["parent_sku"] for t in targets}),
            "targets": targets[:200],
            "skipped": skipped,
        }

    if not targets:
        return {
            "ok": False,
            "state": "paused",
            "campaigns": 0,
            "success": [],
            "failed": [],
            "skipped": skipped,
            "error": "选中的父体都没有可关闭的活动",
        }

    shop = db.get_shop(req.shop_id) or {}
    ctx = (sf.use_account(str(shop.get("account_id") or ""))
           if shop.get("account_id") else contextlib.nullcontext())
    with ctx:
        result = sf.set_campaign_state(
            [t["campaign_id"] for t in targets], state="paused", shop_id=req.shop_id
        )

    # 状态变了，广告覆盖缓存必须作废，否则表格还显示「已开启」
    with _AD_COVERAGE_LOCK:
        _AD_COVERAGE_CACHE.pop(req.shop_id, None)
    # 展开行用的活动列表也缓存了 state，一并作废
    try:
        from core import product_board as pb

        pb.clear_campaign_cache(req.shop_id)
    except Exception:  # noqa: BLE001 - 清缓存失败不能影响操作结果
        pass

    return {
        "ok": result["ok"],
        "state": "paused",
        "campaigns": result["total"],
        "success": result["success"],
        "failed": result["failed"],
        "skipped": skipped,
        "message": (
            f"已暂停 {len(result['success'])} 条活动"
            + (f"，{len(result['failed'])} 条失败" if result["failed"] else "")
        ),
    }


@app.post("/api/product-board/copy-ads")
def product_board_copy_ads(req: ProductBoardCopyRequest):
    """批量复制广告：每个父体挑花费最高的已开启活动，按原配置再建一条。

    复用 ``core.ad_copy`` 的配置抽取与载荷生成，和「出单复制广告」是同一套
    逻辑；区别只是这里不依赖出单，直接按父体筛活动。
    """
    from core import ad_copy as adc

    if not req.parent_skus and not req.campaign_ids:
        raise HTTPException(status_code=400, detail="请至少勾选一条广告活动或一个父 SKU")
    start_date, end_date = _ad_copy_range(req.start_date, req.end_date)
    wanted = {str(s or "").strip() for s in req.parent_skus if str(s or "").strip()}
    wanted_cids = {str(c or "").strip() for c in req.campaign_ids if str(c or "").strip()}
    if not wanted and not wanted_cids:
        raise HTTPException(status_code=400, detail="请至少勾选一条广告活动或一个父 SKU")

    parents = db.get_parent_sku_map(req.shop_id)
    if not parents:
        raise HTTPException(status_code=400, detail="本地库暂无该店铺商品，请先同步商品")

    shop = db.get_shop(req.shop_id) or {}
    ctx = (sf.use_account(str(shop.get("account_id") or ""))
           if shop.get("account_id") else contextlib.nullcontext())
    limit = max(1, min(int(req.max_per_parent or 1), 5))

    with ctx:
        campaigns = sf.fetch_all_campaigns(
            req.shop_id, start_date, end_date, status_list=["enabled"]
        )
        # 两种粒度：勾了具体活动就精确复制那几条；只勾父体就每个父体挑花费最高的 N 条
        target_campaigns: List[Dict[str, Any]] = []
        for camp in campaigns:
            cid = str(camp.get("campaignId") or "")
            if cid and cid in wanted_cids:
                target_campaigns.append(camp)
                continue
            if wanted:
                name = str(camp.get("name") or camp.get("campaignName") or "")
                if adc.parent_from_campaign_name(name, parents.keys()) in wanted:
                    target_campaigns.append(camp)

        if not target_campaigns:
            return {
                "ok": False,
                "created": 0,
                "failures": [],
                "message": "选中的活动 / 父体在区间内没有已开启的广告活动",
            }

        cids = [str(c.get("campaignId") or "") for c in target_campaigns]
        cids = [c for c in cids if c]
        ad_products = sf.fetch_ad_products(
            shop_id=req.shop_id, campaign_ids=cids,
            start_date=start_date, end_date=end_date,
        )
        search_rows = sf.fetch_search_terms(
            req.shop_id, cids, start_date, end_date, "searchKeyword"
        )
        index = adc.build_campaign_index(
            target_campaigns, ad_products, search_rows, parents
        )

        existing = [str(c.get("name") or "") for c in campaigns]
        reserved = {n.lower() for n in existing if n}
        created = 0
        failures: List[Dict[str, Any]] = []
        done_parents: List[str] = []
        previews: List[Dict[str, Any]] = []

        for parent, entries in index.items():
            if wanted_cids:
                # 活动级：勾了哪条复制哪条，不按父体数量截断
                cfgs = [cfg for cid, cfg in entries.items() if cid in wanted_cids]
            else:
                cfgs = sorted(
                    entries.values(),
                    key=lambda c: float((c.get("performance") or {}).get("ad_cost") or 0),
                    reverse=True,
                )[:limit]
            for cfg in cfgs:
                try:
                    new_name = adc.next_copy_name(cfg.get("name") or "广告活动", reserved)
                    payloads = adc.copy_payloads(cfg, req.shop_id, new_name)
                except Exception as exc:  # noqa: BLE001 - 配置不完整也写进失败集
                    failures.append({
                        "parent_sku": parent,
                        "campaign_name": cfg.get("name") or "",
                        "reason": str(exc),
                    })
                    continue
                for payload in payloads:
                    payload_name = str((payload.get("spCampaignInfo") or {}).get("name") or "")
                    if payload_name:
                        reserved.add(payload_name.lower())
                    if req.dry_run:
                        info = payload.get("spCampaignInfo") or {}
                        target = payload.get("spTargetInfo") or {}
                        previews.append({
                            "parent_sku": parent,
                            "source_name": cfg.get("name") or "",
                            "new_name": payload_name or new_name,
                            "daily_budget": info.get("dailyBudget"),
                            "strategy": info.get("strategy"),
                            "auto_target": bool(target.get("autoTarget")),
                            "keyword_count": len(target.get("keywordTarget") or []),
                            "product_count": len(target.get("productTarget") or []),
                        })
                        continue
                    try:
                        resp = sf.create_sp_ad(payload)
                        checked = sf.check_create_result(resp)
                        if checked.get("ok"):
                            created += 1
                            if parent not in done_parents:
                                done_parents.append(parent)
                        else:
                            failures.append({
                                "parent_sku": parent,
                                "campaign_name": payload_name or new_name,
                                "reason": str(checked.get("message") or "创建失败")[:300],
                            })
                    except Exception as exc:  # noqa: BLE001
                        failures.append({
                            "parent_sku": parent,
                            "campaign_name": payload_name or new_name,
                            "reason": str(exc)[:300],
                        })

    if req.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "created": 0,
            "preview": previews,
            "failures": failures,
            "message": f"将创建 {len(previews)} 条广告活动（预览，未执行）",
        }

    return {
        "ok": created > 0 and not failures,
        "created": created,
        "parents": len(done_parents),
        "failures": failures,
        "message": f"已创建 {created} 条广告活动"
                   + (f"，{len(failures)} 条失败" if failures else ""),
    }


@app.get("/api/product-board/campaigns-all")
def product_board_campaigns_all(
    shop_id: str,
    preset: str = "last30",
    start: str = "",
    end: str = "",
    refresh: int = 0,
):
    """一次取全店广告活动明细，按父体分好，前端展开行直接本地渲染。

    活动列表接口本身带花费 / 订单 / 销售额，所以不需要逐父体再打接口。
    结果落本地快照 30 分钟，重复打开不用等。
    """
    from core import product_board as pb

    period = pb.resolve_period(preset, start, end)
    # 覆盖率缓存里有 campaignId → 父体的准确归属，有就顺手带上；
    # 没有也不触发新请求（展开行靠活动名前缀认领即可）。
    cov_map: Dict[str, Any] = {}
    now = time.time()
    with _AD_COVERAGE_LOCK:
        hit = _AD_COVERAGE_CACHE.get(shop_id)
    if hit and now - hit["ts"] < _AD_COVERAGE_TTL:
        cov_map = hit["data"].get("coverage") or {}
    data = pb.build_all_campaign_details(
        shop_id, period["start"], period["end"],
        refresh=bool(refresh), coverage=cov_map,
    )
    return {**data, "shop_id": shop_id,
            "range": {"start": period["start"], "end": period["end"]}}


@app.get("/api/product-board/export")
def product_board_export(
    shop_id: str,
    preset: str = "last30",
    start: str = "",
    end: str = "",
    coverage: int = 0,
):
    """把当前区间导成 CSV（Excel 可直接打开）。

    ``coverage=1`` 时品名优先用广告活动名里的那个，跟界面显示保持一致
    （走覆盖率缓存，不会再等一分钟）。
    """
    from core import product_board as pb

    period = pb.resolve_period(preset, start, end)
    cov_map = None
    details = None
    if coverage:
        payload, _cached = _load_coverage(shop_id, days=60)
        if payload.get("ok"):
            cov_map = payload.get("coverage") or None
        if cov_map:
            det = pb.build_all_campaign_details(
                shop_id, period["start"], period["end"], coverage=cov_map
            )
            if det.get("ok"):
                details = det.get("by_parent") or {}
    data = pb.load_board(
        shop_id, period["start"], period["end"],
        coverage=cov_map, campaign_details=details,
    )
    if not data.get("ok"):
        raise HTTPException(status_code=400, detail=data.get("error") or "导出失败")

    headers = [
        "父SKU", "父ASIN", "MSKU", "品名", "商品库品名", "在线状态",
        "销量", "订单数", "销售额", "广告花费", "广告销售额", "ACOS", "TACOS",
        "今日广告花费", "昨日广告花费", "单件成本", "毛利润", "毛利率",
        "开启广告花费",
    ]
    lines = [",".join(headers)]
    for r in data["rows"]:
        lines.append(",".join(_csv_cell(v) for v in (
            r["parent_sku"], r["parent_asin"], r["msku"],
            r.get("campaign_title") or r["title"], r["title"], r["status_label"],
            r["qty"], r["orders"], r["sales"], r["ad_cost"], r["ad_sales"],
            r["acos"], r["tacos"], r["today_cost"], r["yday_cost"],
            r["unit_cost"], r["profit"], r["profit_rate"], r.get("ad_cost_on"),
        )))

    filename = f"product_board_{shop_id}_{period['start']}_{period['end']}.csv"
    return Response(
        content="\ufeff" + "\r\n".join(lines),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/shops/{shop_id}/portfolios")

def get_portfolios(shop_id: str, refresh: int = 0):
    """返回该店铺可选的广告组合列表（用于「移动到广告组合」下拉）。"""
    from core import portfolio as pf

    now = time.time()
    with _PORTFOLIO_LOCK:
        cached = _PORTFOLIO_CACHE.get(shop_id)
    if cached and not refresh and now - cached["ts"] < _PORTFOLIO_TTL:
        return {"ok": True, "shop_id": shop_id,
                "portfolios": cached["data"], "cached": True}

    if not sf.has_valid_cookies():
        return {"ok": False, "shop_id": shop_id, "portfolios": [],
                "error": "赛狐 Cookie 未配置或已过期"}

    try:
        shop = db.get_shop(shop_id) or {}
        acc_id = shop.get("account_id") or ""
        ctx = sf.use_account(acc_id) if acc_id else contextlib.nullcontext()
        with ctx:
            items = pf.list_portfolios(shop_id)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "shop_id": shop_id, "portfolios": [],
                "error": f"读取广告组合失败：{exc}"}

    with _PORTFOLIO_LOCK:
        _PORTFOLIO_CACHE[shop_id] = {"ts": now, "data": items}
    return {"ok": True, "shop_id": shop_id, "portfolios": items, "cached": False}


@app.post("/api/auto-ads/move-to-portfolio")
def move_to_portfolio(req: MovePortfolioRequest):
    """把指定父 SKU 的**已开启**广告活动移动到目标广告组合。

    流程：
      1. 读该店铺的父 SKU 广告状态（复用 ad-coverage 的缓存）
      2. 只收 ``enabled_campaign_ids``，暂停 / 归档一律跳过
      3. 去重后一次调用赛狐 ``portfolio/movePortFolioData``

    返回里带 ``skipped``：那些没有开启中活动的父 SKU（不报错，只是不动）。
    """
    from core import portfolio as pf

    shop_id = (req.shop_id or "").strip()
    parent_skus = [str(x).strip() for x in (req.parent_skus or []) if str(x).strip()]
    portfolio_id = str(req.portfolio_id or "").strip()

    if not shop_id:
        raise HTTPException(status_code=400, detail="缺少 shop_id")
    if not parent_skus:
        raise HTTPException(status_code=400, detail="请先勾选要移动的父 SKU")
    if not portfolio_id:
        raise HTTPException(status_code=400, detail="请选择目标广告组合")

    payload, _ = _load_coverage(shop_id, days=60, refresh=False)
    if payload.get("ok") is False:
        raise HTTPException(status_code=400, detail=payload.get("error") or "读取广告状态失败")

    coverage = payload.get("coverage") or {}
    campaign_ids: List[str] = []
    seen = set()
    skipped: List[str] = []
    matched: List[str] = []

    for psku in parent_skus:
        entry = coverage.get(psku) or {}
        ids = entry.get("enabled_campaign_ids") or []
        if not ids:
            skipped.append(psku)
            continue
        matched.append(psku)
        for cid in ids:
            cid = str(cid)
            if cid and cid not in seen:
                seen.add(cid)
                campaign_ids.append(cid)

    if not campaign_ids:
        return {
            "ok": False,
            "message": "勾选的父 SKU 没有开启中的广告活动（暂停的不移动）",
            "parent_skus": len(parent_skus),
            "matched_parents": 0,
            "campaigns": 0,
            "skipped": skipped,
        }

    shop = db.get_shop(shop_id) or {}
    acc_id = shop.get("account_id") or ""
    ctx = sf.use_account(acc_id) if acc_id else contextlib.nullcontext()
    with ctx:
        result = pf.move_campaigns(shop_id, campaign_ids, portfolio_id)

    return {
        "ok": bool(result.get("ok")),
        "message": result.get("message"),
        "parent_skus": len(parent_skus),
        "matched_parents": len(matched),
        "campaigns": len(campaign_ids),
        "moved": result.get("moved", 0),
        "failed_ids": result.get("failed_ids") or [],
        "skipped": skipped,
    }


# ===========================================================================
# 广告组合客单价排名与批量改名（v2.26）
# ===========================================================================
# 全部逻辑在 core/portfolio_rename.py：组合 → 活动 → 广告商品 → 父 SKU →
# 客单价中位数 → 排名 → 新名字。这里只负责账号上下文、参数校验和日志查询。
@app.post("/api/portfolio-rename/preview")
def portfolio_rename_preview(req: PortfolioRenamePreviewRequest):
    """生成改名预览（不写任何数据）。

    网络请求：每个组合 1~2 次活动列表 + ⌈活动数/80⌉ 次广告商品 + 1 次全店
    活动名（判重名）。单组合通常 4~10 秒。
    """
    from core import portfolio_rename as prn

    shop_id = (req.shop_id or "").strip()
    if not shop_id:
        raise HTTPException(status_code=400, detail="缺少 shop_id")
    portfolio_ids = [str(x).strip() for x in (req.portfolio_ids or []) if str(x).strip()]
    if not portfolio_ids:
        raise HTTPException(status_code=400, detail="请先勾选至少一个广告组合")

    if not sf.has_valid_cookies():
        return {"ok": False, "rows": [], "error": "赛狐 Cookie 未配置或已过期，请先登录"}

    shop = db.get_shop(shop_id) or {}
    acc_id = shop.get("account_id") or ""
    ctx = sf.use_account(acc_id) if acc_id else contextlib.nullcontext()
    try:
        with ctx:
            portfolios = _portfolio_list(shop_id)
            data = prn.build_preview(
                shop_id,
                portfolios,
                portfolio_ids,
                include_paused=bool(req.include_paused),
                keep_old_date=bool(req.keep_old_date),
            )
    except Exception as exc:  # noqa: BLE001 - 统一降级成前端可读的错误
        return {"ok": False, "rows": [], "error": f"生成预览失败：{exc}"}
    return data


@app.post("/api/portfolio-rename/apply")
def portfolio_rename_apply(req: PortfolioRenameApplyRequest):
    """批量改名（分批调用，每批 20 条由前端控制）。

    - 只接受勾选且无异常的行；服务端再校验一次长度 / 空值 / 与原名相同
    - 串行 + 0.3 秒间隔，避免触发赛狐限流
    - 每条的改名前后的对照都写本地 ``campaign_rename_log``
    """
    from core import portfolio_rename as prn

    shop_id = (req.shop_id or "").strip()
    if not shop_id:
        raise HTTPException(status_code=400, detail="缺少 shop_id")
    items = [dict(x) for x in (req.items or []) if isinstance(x, dict)]
    if not items:
        raise HTTPException(status_code=400, detail="没有要改名的活动")

    if not sf.has_valid_cookies():
        return {"ok": False, "error": "赛狐 Cookie 未配置或已过期，请先登录",
                "success": [], "failed": []}

    shop = db.get_shop(shop_id) or {}
    acc_id = shop.get("account_id") or ""
    ctx = sf.use_account(acc_id) if acc_id else contextlib.nullcontext()
    with ctx:
        return prn.apply_renames(shop_id, items, batch_id=req.batch_id)


@app.get("/api/portfolio-rename/log")
def portfolio_rename_log(shop_id: str = "", limit: int = 200):
    """最近 N 条改名前后的对照记录（新的在前），用于排查 / 回滚。"""
    from core import portfolio_rename as prn

    try:
        rows = prn.log_list(shop_id.strip(), limit)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "rows": [], "error": str(exc)}
    return {"ok": True, "rows": rows}


# ===========================================================================
# 父 SKU 出单量 / 历史广告花费（v2.14）
# ===========================================================================
# 用户要判断「哪些品烧了钱却没出单」，需要两列数字：
#   1. 这个父体最近 N 天卖了多少件
#   2. 它的广告一共花了多少钱
# 数据来自赛狐「产品分析」的父 ASIN 维度报表，取数逻辑在 core/product_sales.py。
# 一次查询单店 90 天约 5 秒，所以必须缓存 —— 切店铺 / 改排序不能反复打接口。
_SALES_CACHE: Dict[str, Dict[str, Any]] = {}
_SALES_TTL = 900            # 15 分钟（比广告状态久一点，销量变化没那么快）
_SALES_LOCK = threading.Lock()


@app.get("/api/shops/{shop_id}/sales-metrics")
def get_sales_metrics(shop_id: str, days: int = 90, refresh: int = 0):
    """返回该店铺每个父 SKU 的出单量与历史广告花费。

    - ``days``：回看天数（1~365，默认 90）
    - ``refresh=1`` 强制重新拉取赛狐数据
    - 缓存 15 分钟，key 带上天数（不同区间互不覆盖）
    - 拉取失败时返回 ``ok=false``，前端显示「—」而不是误判成「0 单」
    """
    from core import product_sales as ps   # 延迟导入，保持启动依赖清爽

    days = max(1, min(int(days), 365))
    cache_key = f"{shop_id}:{days}"
    now = time.time()
    with _SALES_LOCK:
        cached = _SALES_CACHE.get(cache_key)
    if cached and not refresh and now - cached["ts"] < _SALES_TTL:
        return {**cached["data"], "cached": True}

    mapping = db.get_parent_asin_map(shop_id)
    if not mapping:
        return {
            "ok": False,
            "error": "本地库暂无该店铺的父 ASIN 映射，请先同步商品",
            "shop_id": shop_id,
            "metrics": {},
            "summary": None,
        }
    if not sf.has_valid_cookies():
        return {
            "ok": False,
            "error": "赛狐 Cookie 未配置或已过期，无法读取出单 / 花费数据",
            "shop_id": shop_id,
            "metrics": {},
            "summary": None,
        }

    try:
        shop = db.get_shop(shop_id) or {}
        acc_id = shop.get("account_id") or ""
        ctx = sf.use_account(acc_id) if acc_id else contextlib.nullcontext()
        with ctx:
            data = ps.fetch_shop_metrics(shop_id, days=days, asin_to_parent=mapping)
    except Exception as exc:  # noqa: BLE001 - 失败要降级成「—」
        return {
            "ok": False,
            "error": f"读取赛狐出单 / 花费数据失败：{exc}",
            "shop_id": shop_id,
            "metrics": {},
            "summary": None,
        }

    payload = {
        "ok": True,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        **data,
    }
    with _SALES_LOCK:
        _SALES_CACHE[cache_key] = {"ts": now, "data": payload}
    return {**payload, "cached": False}


# ===========================================================================
# 商品图片代理（v2.6）
# ===========================================================================
# 为什么需要它：商品图存在亚马逊图床（m.media-amazon.com）。国内网络直连经常
# 超时、被运营商拦截，或者被图床的防盗链挡住，浏览器里就只剩白色方块。改成
# 「浏览器 → 本机后端 → 亚马逊」由服务端取图并落盘缓存，只要同步能跑通，图片
# 就一定显示得出来；同一张图只下载一次，后续走本地文件。
_IMG_ALLOWED_HOSTS = (
    "m.media-amazon.com",
    "images-na.ssl-images-amazon.com",
    "images-eu.ssl-images-amazon.com",
    "images-fe.ssl-images-amazon.com",
    "ws-na.amazon-adsystem.com",
)
_IMG_CACHE_DIR = os.path.join(paths.DATA_DIR, "image_cache")
_IMG_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


@app.get("/api/image-proxy")
def image_proxy(u: str):
    """代理亚马逊商品图并本地缓存，避免浏览器直连失败导致图片空白。

    只允许亚马逊图床域名（防 SSRF）；按 URL 的 sha1 落盘，命中缓存直接返回。
    """
    raw = (u or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="缺少图片地址")
    if raw.startswith("//"):
        raw = "https:" + raw
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or parsed.hostname not in _IMG_ALLOWED_HOSTS:
        raise HTTPException(status_code=403, detail="不允许的图片域名")

    # 缩略图换成 200px 版本，40px 的小图放大后太糊
    cache_key = hashlib.sha1(raw.encode("utf-8")).hexdigest()
    cache_path = os.path.join(_IMG_CACHE_DIR, cache_key)
    if os.path.exists(cache_path):
        with open(cache_path, "rb") as fh:
            data = fh.read()
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=604800"},
        )

    try:
        req = urllib.request.Request(
            raw,
            headers={"User-Agent": _IMG_UA, "Accept": "image/*,*/*;q=0.8"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = resp.read()
            ctype = resp.headers.get("Content-Type") or "image/jpeg"
    except Exception as exc:  # noqa: BLE001 - 取图失败不该 500 打断页面
        raise HTTPException(status_code=502, detail=f"取图失败：{exc}") from exc

    if not data:
        raise HTTPException(status_code=502, detail="取图失败：空响应")
    try:
        os.makedirs(_IMG_CACHE_DIR, exist_ok=True)
        with open(cache_path, "wb") as fh:
            fh.write(data)
    except OSError:
        pass  # 缓存写失败不影响返回
    return Response(
        content=data,
        media_type=ctype.split(";")[0].strip() or "image/jpeg",
        headers={"Cache-Control": "public, max-age=604800"},
    )


# ===========================================================================
# v2.0 手动广告模块：搜索词数据
# ===========================================================================
@app.post("/api/search-terms/query")
def query_search_terms(req: SearchTermQueryRequest):
    """多维筛选搜索词数据。"""
    rows = db.query_search_terms(
        shop_id=req.shop_id or None,
        start_date=req.start_date or None,
        end_date=req.end_date or None,
        only_orders=req.only_orders,
        keyword=req.keyword,
        order_by=req.order_by,
        order_desc=req.order_desc,
        limit=req.limit,
        dimension=req.dimension,
        aggregate=req.aggregate,
    )
    total = db.count_search_terms(
        shop_id=req.shop_id or None,
        start_date=req.start_date or None,
        end_date=req.end_date or None,
        only_orders=req.only_orders,
        dimension=req.dimension,
        aggregate=req.aggregate,
    )
    return {
        "rows": rows, "total": total, "limit": req.limit,
        "dimension": req.dimension, "aggregate": req.aggregate,
    }


def _parse_date_range(start_date: str, end_date: str, max_days: int = 92) -> List[str]:
    """把起止日期展开成逐日列表（含两端），最多 ``max_days`` 天。"""
    try:
        start = datetime.date.fromisoformat(str(start_date))
        end = datetime.date.fromisoformat(str(end_date))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"日期格式错误：{exc}") from exc
    if end < start:
        start, end = end, start
    days = (end - start).days + 1
    if days > max_days:
        raise HTTPException(
            status_code=400, detail=f"区间过长（{days} 天），单次最多 {max_days} 天"
        )
    return [(start + datetime.timedelta(days=i)).isoformat() for i in range(days)]


@app.post("/api/sync/search-terms")
def trigger_search_sync(req: SyncTriggerRequest):
    """手动触发搜索词数据拉取（关键词 + 投放 ASIN 双维度）。

    三种用法：
    - ``start_date`` + ``end_date``：按用户所选区间逐日同步（手动广告页用）
    - ``target_date``：只同步该日期
    - 都不传：按 ``days`` 回补最近 N 天（默认 1 = 仅昨天）

    ``force=False``（默认）时**跳过本地已有数据的日期**，只补缺口，
    这样反复点「查询并同步」不会每次都把整个区间重拉一遍。
    """
    try:
        if req.start_date and req.end_date:
            dates = _parse_date_range(req.start_date, req.end_date)
        elif req.target_date:
            dates = [req.target_date]
        else:
            days = max(1, min(int(req.days or 1), 30))
            today = datetime.date.today()
            dates = [
                (today - datetime.timedelta(days=i)).strftime("%Y-%m-%d")
                for i in range(1, days + 1)
            ]

        # 目标店铺：指定了就只同步它；没指定就同步当前账号下的全部店铺，
        # 每家用**自己归属的账号** Cookie，否则会大面积「没有店铺访问权限」。
        if req.shop_id:
            shop = db.get_shop(req.shop_id)
            targets = [(req.shop_id, (shop or {}).get("shop_name", "") or "")]
        else:
            aid = req.account_id or sf.active_account_id()
            targets = [
                (s["shop_id"], s.get("shop_name") or "")
                for s in db.list_shops(aid)
            ]

        results: List[Dict[str, Any]] = []
        skipped = 0
        synced = 0
        healed = 0
        for sid, sname in targets:
            todo = dates
            heal: List[str] = []
            if not req.force:
                todo = [d for d in dates if db.count_rows_for_date(sid, d)["total"] == 0]
                skipped += len(dates) - len(todo)
                # 本地已有数据、但 ASIN 为空的日期：说明上次「活动 → 广告产品」映射
                # 没拉全（限流/超时）。增量同步会跳过这些日期，坏数据永远修不好，
                # 手动广告「按行 ASIN」就一直用不了 → 这里顺手补一次映射。
                heal = [
                    d for d in dates
                    if d not in todo and db.count_missing_asin(sid, d) > 0
                ]
            if not todo and not heal:
                continue
            shop_row = db.get_shop(sid) or {}
            acc_id = shop_row.get("account_id") or req.account_id or ""
            ctx = sf.use_account(acc_id) if acc_id else contextlib.nullcontext()
            with ctx:
                heal_broken = False
                for d in heal:
                    if heal_broken:
                        break
                    try:
                        fix = sync_service.fill_missing_asin(sid, d, d)
                        if fix.get("updated"):
                            healed += 1
                            results.append({
                                "shop_id": sid,
                                "shop_name": sname,
                                "report_date": d,
                                "asin_filled": fix["updated"],
                                "asin_missing": fix["remaining"],
                            })
                        # 一条都补不上、还带错误（多半是这家店不属于当前 Cookie 账号），
                        # 后面的日期也别再试了，否则 30 天 × 3 次重试能卡好几分钟
                        if fix.get("errors") and not fix.get("updated"):
                            heal_broken = True
                            results.append({
                                "shop_id": sid,
                                "shop_name": sname,
                                "report_date": d,
                                "error": f"补全 ASIN 失败：{fix['errors'][0]}",
                            })
                    except Exception as exc:  # noqa: BLE001 - 补全失败不影响主同步
                        heal_broken = True
                        results.append({
                            "shop_id": sid,
                            "shop_name": sname,
                            "report_date": d,
                            "error": f"补全 ASIN 失败：{exc}",
                        })
                for d in todo:
                    # 单店单日失败（权限 / 限流 / 网络）不该让整个区间前功尽弃，
                    # 记一条 error 继续跑下一天，前端会把它显示成「权限提示」
                    try:
                        results.append(
                            sync_service.sync_search_terms_for_shop(sid, sname, d)
                        )
                        synced += 1
                    except Exception as exc:  # noqa: BLE001
                        results.append({
                            "shop_id": sid,
                            "shop_name": sname,
                            "report_date": d,
                            "error": str(exc),
                        })

        return {
            "ok": True,
            "dates": dates,
            "shops": len(targets),
            "synced": synced,      # 实际拉取的「店铺 × 日期」组合数
            "skipped": skipped,    # 因本地已有数据而跳过的组合数
            "healed": healed,      # 顺带补全过 ASIN 的「店铺 × 日期」数
            "results": results,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"同步失败：{exc}")


class FillAsinRequest(BaseModel):
    """补全 ASIN 请求（v2.12）。

    本地已有搜索词、但 asin/msku 为空时用：只回查「活动 → 广告产品」映射，
    不重拉指标，所以几秒钟就能修好一整天。
    """
    shop_id: str = ""
    start_date: str = ""
    end_date: str = ""


@app.post("/api/search-terms/fill-asin")
def fill_search_term_asin(req: FillAsinRequest):
    """给本地空 ASIN 的搜索词补上商品映射。"""
    if not req.shop_id:
        raise HTTPException(400, "请先选择店铺")
    start = (req.start_date or req.end_date or "").strip()
    if not start:
        raise HTTPException(400, "请先选择日期区间")
    end = (req.end_date or start).strip()
    shop = db.get_shop(req.shop_id) or {}
    if not shop:
        raise HTTPException(404, f"店铺不存在：{req.shop_id}")
    acc_id = shop.get("account_id") or ""
    ctx = sf.use_account(acc_id) if acc_id else contextlib.nullcontext()
    try:
        with ctx:
            res = sync_service.fill_missing_asin(req.shop_id, start, end)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"补全 ASIN 失败：{exc}") from exc
    res["ok"] = True
    res["shop_name"] = shop.get("shop_name") or ""
    return res


# ===========================================================================
# v2.4 多账号全量同步
# ===========================================================================
_ACCOUNT_SYNC: Dict[str, Any] = {
    "running": False,
    "kind": "",
    "started_at": "",
    "finished_at": "",
    "accounts": [],
    "results": [],
    "error": "",
}


def _run_account_sync(
    kind: str, target_date: str, days: int, account_ids: List[str]
) -> None:
    _ACCOUNT_SYNC.update({
        "running": True, "kind": kind, "error": "",
        "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "finished_at": "", "accounts": [], "results": [],
    })
    try:
        out = sync_service.sync_all_accounts(
            kind=kind,
            target_date=target_date or None,
            days=days,
            account_ids=account_ids or None,
        )
        _ACCOUNT_SYNC["accounts"] = out.get("accounts", [])
        _ACCOUNT_SYNC["results"] = out.get("results", [])
    except Exception as exc:  # noqa: BLE001 - 后台任务不能把异常抛给线程
        _ACCOUNT_SYNC["error"] = str(exc)
    finally:
        _ACCOUNT_SYNC["running"] = False
        _ACCOUNT_SYNC["finished_at"] = datetime.datetime.now().isoformat(
            timespec="seconds"
        )
        invalidate_shop_access_cache()


@app.post("/api/sync/all-accounts")
def sync_all_accounts(req: SyncAllAccountsRequest):
    """一键同步**所有赛狐账号**（后台执行，前端轮询进度）。

    每个账号用自己的 Cookie 探测店铺、拉取数据，互不覆盖。
    """
    if _ACCOUNT_SYNC["running"]:
        return {"ok": False, "message": "已有全量同步任务在跑，请等待完成"}
    if not sf.list_accounts():
        raise HTTPException(status_code=400, detail="还没有配置任何赛狐账号")
    kind = req.kind if req.kind in ("search", "product", "both") else "search"
    threading.Thread(
        target=_run_account_sync,
        args=(
            kind,
            req.target_date,
            max(1, min(int(req.days or 1), 30)),
            req.account_ids,
        ),
        daemon=True,
    ).start()
    return {"ok": True, "message": "已在后台开始同步所有账号", "kind": kind}


@app.get("/api/sync/all-accounts/status")
def sync_all_accounts_status():
    """查询全量同步进度与结果摘要。"""
    data = dict(_ACCOUNT_SYNC)
    results = data.get("results") or []
    data["summary"] = {
        "accounts": len(data.get("accounts") or []),
        "rows": len(results),
        "errors": sum(1 for r in results if r.get("error")),
    }
    return data


# ---------------------------------------------------------------------------
# v2.5 按日期区间补同步（专治历史缺口：某店某几天从没跑过）
# ---------------------------------------------------------------------------
_RANGE_SYNC: Dict[str, Any] = {
    "running": False,
    "start_date": "",
    "end_date": "",
    "started_at": "",
    "finished_at": "",
    "accounts": [],
    "results": [],
    "error": "",
}


def _run_range_sync(
    start_date: str, end_date: str, account_ids: List[str]
) -> None:
    _RANGE_SYNC.update({
        "running": True, "error": "",
        "start_date": start_date, "end_date": end_date,
        "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "finished_at": "", "accounts": [], "results": [],
    })
    try:
        out = sync_service.sync_all_accounts_range(
            start_date, end_date, account_ids or None
        )
        _RANGE_SYNC["accounts"] = out.get("accounts", [])
        _RANGE_SYNC["results"] = out.get("results", [])
    except Exception as exc:  # noqa: BLE001 - 后台任务不能把异常抛给线程
        _RANGE_SYNC["error"] = str(exc)
    finally:
        _RANGE_SYNC["running"] = False
        _RANGE_SYNC["finished_at"] = datetime.datetime.now().isoformat(
            timespec="seconds"
        )
        invalidate_shop_access_cache()


@app.post("/api/sync/search-terms/range")
def sync_search_terms_range(req: SyncRangeRequest):
    """按指定日期区间补同步搜索词 + 投放 ASIN（后台执行，前端轮询进度）。"""
    if _RANGE_SYNC["running"]:
        return {"ok": False, "message": "已有区间补同步任务在跑，请等待完成"}
    if _ACCOUNT_SYNC["running"]:
        return {"ok": False, "message": "全量同步正在运行，请等它结束后再补区间"}
    if not sf.list_accounts():
        raise HTTPException(status_code=400, detail="还没有配置任何赛狐账号")

    try:
        d0 = datetime.date.fromisoformat(str(req.start_date).strip())
        d1 = datetime.date.fromisoformat(str(req.end_date).strip())
    except ValueError:
        raise HTTPException(
            status_code=400, detail="日期格式应为 YYYY-MM-DD，例如 2026-11-01"
        )
    if d0 > d1:
        d0, d1 = d1, d0
    span = (d1 - d0).days + 1
    if span > 90:
        raise HTTPException(status_code=400, detail=f"单次最多补 90 天，当前 {span} 天")

    start_s = d0.strftime("%Y-%m-%d")
    end_s = d1.strftime("%Y-%m-%d")
    threading.Thread(
        target=_run_range_sync,
        args=(start_s, end_s, req.account_ids),
        daemon=True,
    ).start()
    return {
        "ok": True,
        "message": f"已开始补同步 {start_s} ~ {end_s}（{span} 天）",
        "start_date": start_s,
        "end_date": end_s,
        "days": span,
    }


@app.get("/api/sync/search-terms/range/status")
def sync_search_terms_range_status():
    """查询区间补同步进度与结果摘要。"""
    data = dict(_RANGE_SYNC)
    results = data.get("results") or []
    data["summary"] = {
        "accounts": len(data.get("accounts") or []),
        "rows": len(results),
        "errors": sum(1 for r in results if r.get("error")),
    }
    return data


# ===========================================================================
# v2.0 手动广告模块：一键创建
# ===========================================================================
@app.post("/api/manual-ads/export-bulk")
def export_manual_bulk(req: ManualAdExportRequest):
    """导出手动关键词广告 Bulk Excel。

    生成包含 Campaign、Ad Group、Product Ad、Keyword 层级的标准亚马逊批量表。
    """
    buffer = generate_manual_keyword_bulk(req.campaigns, req.settings)
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=amazon_bulk_ads_manual.xlsx"},
    )


@app.post("/api/manual-ads/create-via-api")
def create_manual_via_api(req: ManualAdCreateRequest):
    """一键通过赛狐接口直接创建手动广告。

    将手动广告活动、广告组、广告商品、投放关键词 / ASIN 推送到赛狐后台。

    赛狐的 ``keywordTarget`` 是二选一开关，同一活动无法同时提交关键词与商品投放；
    当一个活动两者都有时，这里自动拆成「关键词活动」+「原名称_ASIN 活动」两次创建。
    Bulk 导出不受此限制（亚马逊允许同一广告组混合两种投放行）。
    """
    if not sf.has_valid_cookies():
        raise HTTPException(
            status_code=401,
            detail="赛狐 Cookie 未配置或已过期，请先在 Cookie 设置中导入登录态",
        )

    # 竞价策略默认「仅降低」（v2.30）：页面没单独指定就跟随设置里的竞价策略，
    # 设置也没传时兜底 legacyForSales（赛狐枚举 = 动态竞价-只降低）
    _req_strategy = _AUTO_STRATEGY_MAP.get(
        str((req.settings or {}).get("bidding_strategy") or "").strip(),
        "legacyForSales",
    )

    results = []
    for seq, campaign in enumerate(req.campaigns, 1):
        cname = campaign.get("campaign_name", "") or \
            f"{campaign.get('parent_sku', '')}_手动_{seq}"
        try:
            # 前端字段（keyword_text / match_type）→ 赛狐接口字段（keywordText / matchType）
            keywords = [
                {
                    "keywordText": kw.get("keywordText") or kw.get("keyword_text", ""),
                    "matchType": kw.get("matchType") or kw.get("match_type", "exact"),
                    "bid": str(kw.get("bid", 15)),
                }
                for kw in (campaign.get("keywords", []) or [])
            ]
            raw_products = campaign.get("products")
            if raw_products is None:
                raw_products = campaign.get("children", []) or []
            # 广告组商品：SKU 为空赛狐就建不出 Product Ad，结果是活动建出来了、
            # 广告组里却没有商品 —— 亚马逊标 CAMPAIGN_INCOMPLETE（「不完整」）。
            # 实测这样建的两个活动，查广告商品都是 0 条。
            # 所以这里先过滤掉残缺项，空的话下面直接报错跳过，不往赛狐写脏数据。
            products: List[Dict[str, str]] = []
            _seen_prod = set()
            for p in raw_products:
                sku = str(p.get("sku") or p.get("msku") or "").strip()
                asin = str(p.get("asin") or "").strip().upper()
                if not sku or (sku, asin) in _seen_prod:
                    continue
                _seen_prod.add((sku, asin))
                products.append({"sku": sku, "asin": asin})
            # 手动 ASIN 商品投放（与 Bulk 用的是同一批 ASIN）
            asins = [
                a for a in (str(x).strip().upper() for x in (campaign.get("asins") or []))
                if len(a) == 10 and a.isalnum() and a.startswith("B0")
            ]
            asin_bid = str(campaign.get("asin_bid") or campaign.get("default_bid", 25))
            targetings = [
                {"type": "asin", "asin": a, "bid": asin_bid}
                for a in dict.fromkeys(asins)
            ]

            common = dict(
                # v2.20：按品类批量投放时，一次请求里可能混着多个店铺的父体，
                # 每个活动自带 shop_id 就建到对应店铺，缺省才用请求级 shop_id。
                shop_id=campaign.get("shop_id") or req.shop_id,
                daily_budget=str(campaign.get("daily_budget", 100)),
                start_date=campaign.get("start_date", ""),
                end_date=campaign.get("end_date", ""),
                portfolio_id=campaign.get("portfolio_id", ""),
                strategy=_manual_strategy_of(campaign.get("strategy"), _req_strategy),
                default_bid=str(campaign.get("default_bid", 25)),
                products=products,
                placement_top=campaign.get("placement_top"),
                placement_product_page=campaign.get("placement_product_page"),
                placement_rest_of_search=campaign.get("placement_rest_of_search"),
            )

            # 赛狐 keywordTarget 是二选一开关：同一活动不能同时提交关键词与商品投放。
            # 两者都有时自动拆成两个活动（ASIN 活动名称加 _ASIN 后缀），避免静默丢投放。
            submissions = []
            if keywords:
                submissions.append((cname, True, keywords, []))
            if targetings:
                submissions.append((cname + ("_ASIN" if keywords else ""),
                                    False, [], targetings))
            if not submissions:
                submissions.append((cname, True, [], []))

            # 广告组里没有商品的活动一定是「不完整」，建了等于给用户埋雷
            if not products:
                results.append({
                    "campaign_name": cname,
                    "success": False,
                    "errors": [
                        "广告组里没有商品（SKU / ASIN 为空），赛狐会建出一个「不完整」活动，"
                        "已跳过。请确认这一行能认出自己的父 SKU，且该店商品库已同步"
                    ],
                })
                continue

            for sub_name, kw_target, kws, tgs in submissions:
                payload = sf.build_manual_ad_payload(
                    campaign_name=sub_name,
                    group_name=campaign.get("group_name") or sub_name,
                    keyword_target=kw_target,
                    keywords=kws,
                    targetings=tgs,
                    **common,
                )
                resp = sf.create_sp_ad(payload)
                check = sf.check_create_result(resp)
                results.append({
                    "campaign_name": sub_name,
                    "target_type": "keyword" if kw_target else "asin",
                    "split": len(submissions) > 1,
                    **check,
                })
        except Exception as exc:
            results.append({
                "campaign_name": cname,
                "success": False,
                "errors": [str(exc)],
            })

    return {"ok": True, "results": results}


# ===========================================================================
# v2.20 品类库 + 按品类批量投放
# ===========================================================================
class ProductCategoryRequest(BaseModel):
    """品类规则。词表都是逗号/换行分隔的原文，后端解析。"""

    id: Optional[int] = None
    name: str
    zh_keywords: str = ""
    ja_keywords: str = ""
    exclude_keywords: str = ""
    default_keyword: str = ""


class CategoryMatchRequest(BaseModel):
    """按品类匹配商品。

    ``shop_ids`` 留空 = 全部店铺（按店铺逐个匹配，结果里带 shop_id）。
    """

    shop_ids: Optional[List[str]] = None
    zh_keywords: str = ""
    ja_keywords: str = ""
    exclude_keywords: str = ""
    # v2.21：前端「按标题检索」专用。空格也分词（ちゃぶ台 座卓），只查日文原标题。
    title_keywords: str = ""
    limit: int = 2000


@app.get("/api/product-categories")
def list_product_categories():
    """列出品类库。"""
    return {"categories": db.list_product_categories()}


@app.post("/api/product-categories")
def save_product_category(req: ProductCategoryRequest):
    """新增 / 更新品类规则（同名覆盖）。"""
    if not (req.name or "").strip():
        raise HTTPException(status_code=400, detail="品类名称不能为空")
    try:
        row = db.upsert_product_category(
            name=req.name,
            zh_keywords=req.zh_keywords,
            ja_keywords=req.ja_keywords,
            exclude_keywords=req.exclude_keywords,
            default_keyword=req.default_keyword,
            cat_id=req.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "category": row, "categories": db.list_product_categories()}


@app.delete("/api/product-categories/{cat_id}")
def delete_product_category(cat_id: int):
    """删除品类规则。"""
    if not db.delete_product_category(cat_id):
        raise HTTPException(status_code=404, detail=f"品类不存在：{cat_id}")
    return {"ok": True, "categories": db.list_product_categories()}


@app.post("/api/product-categories/match")
def match_product_category(req: CategoryMatchRequest):
    """按品类规则匹配本地商品库，返回**父体**粒度的候选清单。

    一个父体只要有一个子体命中（且没被排除词挡掉）就整父体入选，
    投放时铺该父体全部子体 —— 与手动广告其他模式的「父体铺子体」一致。
    """
    if req.title_keywords.strip():
        # 新的「选店铺 → 按日文标题词检索」流程：只查 raw_title，空格也算分隔符。
        zh, ja = [], pcat.parse_title_terms(req.title_keywords)
    else:
        zh = pcat.parse_terms(req.zh_keywords)
        ja = pcat.parse_terms(req.ja_keywords)
    ex = pcat.parse_terms(req.exclude_keywords)
    if not zh and not ja:
        raise HTTPException(
            status_code=400,
            detail="至少要有一个命中词：中文品名或日文原标题，否则会把全库商品都匹配出来",
        )

    shop_ids = [str(s) for s in (req.shop_ids or []) if str(s).strip()]
    shops = db.list_shops()
    names = {str(s.get("shop_id")): str(s.get("shop_name") or s.get("shop_id"))
             for s in shops}
    if not shop_ids:
        shop_ids = [str(s.get("shop_id")) for s in shops]

    rows: List[Dict[str, Any]] = []
    for sid in shop_ids:
        rows.extend(db.get_products_by_shop(sid))

    parents = pcat.match_parents(
        rows, shop_names=names,
        zh_keywords=zh, ja_keywords=ja, exclude_keywords=ex,
        limit=req.limit,
    )
    return {
        "ok": True,
        "rows": parents,
        "summary": pcat.build_category_summary(parents),
        "terms": {"zh": zh, "ja": ja, "exclude": ex,
                  "title": ja if req.title_keywords.strip() else []},
    }


# ===========================================================================
# v2.22 出单复制广告
# ===========================================================================
def _ad_copy_range(start_date: str, end_date: str) -> tuple:
    """校验出单区间；留空时默认最近 30 天（含当天）。"""
    today = datetime.date.today()
    try:
        end = datetime.date.fromisoformat(end_date) if end_date else today
        start = datetime.date.fromisoformat(start_date) if start_date else end - datetime.timedelta(days=29)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式必须是 YYYY-MM-DD") from exc
    if end < start:
        raise HTTPException(status_code=400, detail="结束日期不能早于开始日期")
    if (end - start).days > 365:
        raise HTTPException(status_code=400, detail="出单区间最多支持 365 天")
    return start.isoformat(), end.isoformat()


def _ad_copy_campaign_window(end_date: str) -> str:
    """广告配置回溯窗口：当前活动可能早于所选出单区间，固定多看 90 天。"""
    end = datetime.date.fromisoformat(end_date)
    return (end - datetime.timedelta(days=89)).isoformat()


def _ad_copy_add_warning(preview: Dict[str, Any], text: str) -> None:
    """给预览补一条提示，重复读取本地快照时不重复堆叠。"""
    warnings = preview.setdefault("warnings", [])
    if text not in warnings:
        warnings.append(text)


def _ad_copy_campaign_names(campaigns: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """本地只存活动 ID + 名称，用于防重名；完整配置已经在预览 rows 里。

    全店活动原始行有 3000+ 条、约 11MB，每个日期区间都存一份会让数据库迅速膨胀。
    复制前本来就会强制同步赛狐，所以本地不需要保留完整活动行。
    """
    out: List[Dict[str, str]] = []
    for c in campaigns or []:
        cid = str(c.get("campaignId") or c.get("campaign_id") or "")
        name = str(c.get("name") or "")
        if cid or name:
            out.append({"campaignId": cid, "name": name})
    return out


def _ad_copy_snapshot(shop_id: str, start_date: str, end_date: str,
                      refresh: bool = False) -> tuple:
    """读预览：本地快照优先，过期 / 手动同步才调赛狐。

    返回 ``(预览数据, 原始活动列表)``。``refresh=True`` 用于「同步赛狐状态」
    和复制前的强制核对，不会走本地快照。
    """
    shop = db.get_shop(shop_id)
    if not shop:
        raise HTTPException(status_code=404, detail=f"店铺不存在：{shop_id}")

    account_id = str(shop.get("account_id") or "")
    local = None
    local_error = ""
    if not refresh:
        try:
            local = adcs.load_snapshot(account_id, shop_id, start_date, end_date)
        except Exception as exc:  # noqa: BLE001 - 本地库异常不能阻断赛狐读取
            local_error = str(exc)
        if local and local["sync"].get("fresh"):
            preview = local["preview"]
            if not sf.has_valid_cookies():
                _ad_copy_add_warning(
                    preview,
                    "当前显示本地快照；赛狐 Cookie 未配置或已过期，复制前请先登录",
                )
            return preview, local["campaigns"]

    if not sf.has_valid_cookies():
        if local:
            preview = local["preview"]
            preview["sync"]["fresh"] = False
            preview["sync"]["stale"] = True
            _ad_copy_add_warning(
                preview,
                f"赛狐 Cookie 未配置或已过期，已显示上次本地快照（{preview['sync'].get('synced_at')}）",
            )
            return preview, local["campaigns"]
        raise HTTPException(
            status_code=401,
            detail="赛狐 Cookie 未配置或已过期，请先在「同步与 Cookie 设置」导入登录态",
        )

    parents = db.get_parent_sku_map(shop_id)
    meta = {str(g.get("parent_sku") or ""): g
            for g in db.get_products_grouped_by_parent(shop_id)}
    warnings: List[str] = []
    if local_error:
        warnings.append(f"本地快照读取失败，已改为直接读赛狐：{local_error}")
    if not parents:
        warnings.append("本地库暂无该店铺商品，请先同步商品；出单商品无法归到父 SKU 时不会列出")

    cfg_start = _ad_copy_campaign_window(end_date)
    from core import product_sales as ps
    orders: List[Dict[str, Any]] = []
    order_parents: Dict[str, Dict[str, Any]] = {}
    order_stats: Dict[str, Any] = {}
    campaigns: List[Dict[str, Any]] = []
    matched_campaigns: List[Dict[str, Any]] = []
    ad_products: List[Dict[str, Any]] = []
    search_rows: List[Dict[str, Any]] = []
    context = (sf.use_account(account_id)
               if account_id else contextlib.nullcontext())
    try:
        with context:
            if not sf.has_valid_cookies():
                raise HTTPException(
                    status_code=401,
                    detail="该店铺绑定的赛狐账号没有有效 Cookie，请到「同步与 Cookie 设置」切换账号",
                )
            # 订单接口很快（通常 <1s），先拿到本次真正关心的父体，避免把全店
            # 3000+ 条活动的广告商品 / 报表全拉一遍（那要两分钟）。
            orders = ps.fetch_shop_orders(shop_id, start_date, end_date)
            order_parents, order_stats = adc.build_order_parents(
                orders,
                {**db.get_parent_asin_map(shop_id), **db.get_child_asin_map(shop_id)},
                parents.keys(),
                msku_to_parent=db.get_msku_sku_map(shop_id),
                parent_asin_to_parent=db.get_parent_asin_map(shop_id),
                sku_prefix_matcher=ps._match_by_sku_prefix,
            )
            campaigns = sf.fetch_all_campaigns(shop_id, cfg_start, end_date, page_size=500)

            # 活动名大多带父 SKU / 子 SKU。先按出单父体把活动缩到几十条，
            # 再拉广告商品和投放报表，耗时从分钟级降到十秒级。
            name_keys: Dict[str, str] = {}
            for parent in order_parents:
                name_keys[parent] = parent
                for sku in parents.get(parent, []) or []:
                    name_keys[sku] = parent
            # 活动名里的 SKU 大小写可能和本地库不同（tt11 / TT11），必须按大写反查
            name_keys_upper = {k.upper(): v for k, v in name_keys.items()}
            matched_parents: Set[str] = set()
            for c in campaigns:
                hit = adc.parent_from_campaign_name(c.get("name") or "", name_keys.keys())
                if hit:
                    matched_campaigns.append(c)
                    matched_parents.add(name_keys_upper[hit.upper()])
            campaign_ids = [str(c.get("campaignId") or "") for c in matched_campaigns
                            if c.get("campaignId")]
            if not campaign_ids and campaigns:
                # 活动名完全认不出 SKU 时退回全量，宁可慢也不能静默漏掉广告
                campaign_ids = [str(c.get("campaignId") or "") for c in campaigns
                                if c.get("campaignId")]
                warnings.append("活动名里认不出父 SKU，已退回全量读取，首轮会比较慢")
            else:
                missing = sorted(set(order_parents) - matched_parents)
                if missing:
                    warnings.append(
                        f"{len(missing)} 个出单父体的活动名不含 SKU，可能漏读广告："
                        + "、".join(missing[:8])
                    )

            if campaign_ids:
                try:
                    ad_products = sf.fetch_ad_products(shop_id, campaign_ids, cfg_start, end_date)
                except Exception as exc:  # noqa: BLE001 - 降级成活动名兜底认父体
                    warnings.append(f"广告商品接口读取失败：{exc}")
                for dim in ("searchKeyword", "searchAsin"):
                    try:
                        rows = sf.fetch_search_terms(shop_id, campaign_ids, cfg_start, end_date, dim)
                    except Exception as exc:  # noqa: BLE001 - 词读不到就提示手动补
                        warnings.append(f"投放数据（{dim}）读取失败：{exc}")
                        rows = []
                    for row in rows:
                        row["_ad_copy_dimension"] = dim
                        search_rows.append(row)
    except HTTPException as exc:
        # 本地有旧快照时，Cookie 失效也先让用户看到上次结果，并明确标注不是最新。
        if local and exc.status_code == 401:
            preview = local["preview"]
            preview["sync"]["fresh"] = False
            preview["sync"]["stale"] = True
            _ad_copy_add_warning(
                preview,
                f"赛狐登录态失效，已显示上次本地快照（{preview['sync'].get('synced_at')}）：{exc.detail}",
            )
            return preview, local["campaigns"]
        raise
    except Exception as exc:  # noqa: BLE001 - 前端要拿到可操作的失败原因
        if local:
            preview = local["preview"]
            preview["sync"]["fresh"] = False
            preview["sync"]["stale"] = True
            _ad_copy_add_warning(
                preview,
                f"赛狐读取失败，已显示上次本地快照（{preview['sync'].get('synced_at')}）：{exc}",
            )
            return preview, local["campaigns"]
        raise HTTPException(status_code=502, detail=f"读取赛狐数据失败：{exc}") from exc

    index = adc.build_campaign_index(campaigns, ad_products, search_rows, parents)

    rows: List[Dict[str, Any]] = []
    for parent_sku, stat in order_parents.items():
        info = meta.get(parent_sku, {})
        items = []
        for cfg in index.get(parent_sku, {}).values():
            items.append({
                **cfg,
                "type_label": "自动" if cfg["targeting_type"].lower() == "auto" else "手动",
                "state_label": {
                    "enabled": "已开启", "paused": "已暂停", "archived": "已归档",
                }.get(cfg["state"], cfg["state"] or "未知"),
                "keyword_count": len(cfg.get("keywords") or []),
                "targeting_count": len(cfg.get("targetings") or []),
                "auto_bid_count": len(cfg.get("auto_bids") or []),
                "product_count": len(cfg.get("products") or []),
            })
        items.sort(key=lambda x: (x.get("state") != "enabled", x.get("name") or ""))
        tier = adc.ad_count_tier(len(items))
        rows.append({
            "parent_sku": parent_sku,
            "product_name": info.get("product_name") or "",
            "raw_name": info.get("raw_name") or "",
            # 商品信息一律取本地商品库；订单里的图片只作为本地缺图时的兜底
            "image_url": info.get("image_url") or stat["images"] or "",
            "child_count": len(info.get("children") or []),
            "orders": stat["orders"],
            "order_ids": stat["order_ids"],
            "qty": stat["qty"],
            "cancelled": stat["cancelled"],
            "first_order_date": stat["first_order_date"],
            "last_order_date": stat["last_order_date"],
            "order_dates": stat["order_dates"],
            "campaign_count": len(items),
            "enabled_count": sum(1 for c in items if c["state"] == "enabled"),
            "paused_count": sum(1 for c in items if c["state"] == "paused"),
            "ad_cost": round(sum((c["performance"] or {}).get("ad_cost", 0) for c in items), 2),
            "ad_orders": sum((c["performance"] or {}).get("ad_orders", 0) for c in items),
            "ad_sales": round(sum((c["performance"] or {}).get("ad_sales", 0) for c in items), 2),
            **tier,
            "campaigns": items,
        })
    tier_order = {"none": 0, "low": 1, "mid": 2, "high": 3}
    rows.sort(key=lambda r: (tier_order.get(r["tier"], 9), -r["orders"], -r["qty"], r["parent_sku"]))

    if not campaigns:
        warnings.append("所选范围内没有读到广告活动；复制依赖赛狐广告列表，请扩大下单区间或检查账号权限")
    if order_stats.get("unmapped_items"):
        warnings.append(f"有 {order_stats['unmapped_items']} 条订单明细认不出父 SKU，未列入；通常是商品库未同步")

    preview = {
        "ok": True,
        "shop_id": shop_id,
        "range": {
            "start": start_date, "end": end_date,
            "campaign_start": cfg_start,
            "note": "出单按下单日期；广告配置额外回溯 90 天读取当前活动",
        },
        "rows": rows,
        "summary": {
            "parents": len(rows),
            "campaigns": sum(len(r["campaigns"]) for r in rows),
            "orders": sum(r["orders"] for r in rows),
            "qty": sum(r["qty"] for r in rows),
            "cancelled": sum(r["cancelled"] for r in rows),
            "order_rows": len(orders),
            "tiers": {t: sum(1 for r in rows if r["tier"] == t)
                      for t in ("none", "low", "mid", "high")},
        },
        "warnings": warnings,
    }
    try:
        sync_meta = adcs.save_snapshot(
            account_id, shop_id, start_date, end_date, preview,
            _ad_copy_campaign_names(campaigns),
            ttl_seconds=_AD_COPY_LOCAL_TTL,
        )
    except Exception as exc:  # noqa: BLE001 - 落盘失败不能影响本次预览
        warnings.append(f"本地快照写入失败，本次结果仍可正常使用：{exc}")
        sync_meta = {
            "synced_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "expires_at": "", "ttl_seconds": _AD_COPY_LOCAL_TTL,
            "age_seconds": 0, "fresh": True, "pending_verify": 0,
        }
    preview["sync"] = {**sync_meta, "source": "remote"}
    return preview, campaigns


@app.post("/api/ad-copy/preview")
def preview_ad_copy(req: AdCopyPreviewRequest):
    """按店铺 + 下单区间列出出单父体，以及每个父体下读到的全部广告活动。"""
    start_date, end_date = _ad_copy_range(req.start_date, req.end_date)
    preview, _ = _ad_copy_snapshot(req.shop_id, start_date, end_date, refresh=req.refresh)
    return preview


@app.post("/api/ad-copy/copy")
def create_ad_copy(req: AdCopyCreateRequest):
    """按原活动配置重新创建广告；名称自动顺延 ``原名_复制N``。"""
    if not req.campaign_ids:
        raise HTTPException(status_code=400, detail="请至少选择一个要复制的广告活动")
    start_date, end_date = _ad_copy_range(req.start_date, req.end_date)
    # 复制是写操作：必须按赛狐当前活动名和配置核对，不能拿本地旧快照直接建，
    # 否则可能撞名或复制到已经被改过的预算 / 投放词。浏览仍然走本地优先。
    preview, campaigns = _ad_copy_snapshot(req.shop_id, start_date, end_date, refresh=True)

    flat: Dict[str, Dict[str, Any]] = {}
    for row in preview["rows"]:
        for cfg in row["campaigns"]:
            flat[cfg["campaign_id"]] = cfg
    existing = [str(c.get("name") or "") for c in campaigns]
    reserved = {name.lower() for name in existing if name}

    shop = db.get_shop(req.shop_id) or {}
    context = (sf.use_account(str(shop.get("account_id") or ""))
               if shop.get("account_id") else contextlib.nullcontext())

    results: List[Dict[str, Any]] = []
    failures: List[Dict[str, Any]] = []
    created = 0
    with context:
        for campaign_id in dict.fromkeys(req.campaign_ids):
            cfg = flat.get(str(campaign_id))
            if not cfg:
                failures.append({
                    "campaign_id": str(campaign_id),
                    "campaign_name": str(campaign_id),
                    "reason": "这个活动不在当前预览结果里，请重新检索后再复制",
                    "raw": "",
                })
                continue
            try:
                new_name = adc.next_copy_name(cfg.get("name") or "广告活动", reserved)
                payloads = adc.copy_payloads(cfg, req.shop_id, new_name)
            except Exception as exc:  # noqa: BLE001 - 配置不完整也写进失败集
                failures.append({
                    "campaign_id": str(campaign_id),
                    "campaign_name": cfg.get("name") or "",
                    "reason": str(exc),
                    "raw": cfg.get("config_note") or "",
                })
                continue

            for payload in payloads:
                payload_name = str((payload.get("spCampaignInfo") or {}).get("name") or new_name)
                reserved.add(payload_name.lower())
                sp_target = payload.get("spTargetInfo") or {}
                if sp_target.get("autoTarget"):
                    target_type = "auto"
                elif sp_target.get("keywordTarget"):
                    target_type = "keyword"
                else:
                    target_type = "asin"
                try:
                    resp = sf.create_sp_ad(payload)
                    check = sf.check_create_result(resp)
                except Exception as exc:  # noqa: BLE001 - 网络异常也要逐条留痕
                    check = {"success": False, "errors": [str(exc)]}
                    resp = {}
                if check.get("success"):
                    created += 1
                else:
                    failures.append({
                        "campaign_id": str(campaign_id),
                        "campaign_name": payload_name,
                        "reason": "；".join(check.get("errors") or ["赛狐未返回明确错误"]),
                        "raw": resp,
                    })
                results.append({
                    **check,
                    # 前端用 campaign_id 找原活动；新活动 ID 单独放在 new_campaign_id，
                    # 不能被 check 返回的 campaignId 覆盖，否则即时更新会找不到父体。
                    "campaign_id": str(campaign_id),
                    "source_campaign_id": str(campaign_id),
                    "new_campaign_id": str(check.get("campaign_id") or ""),
                    "source_name": cfg.get("name") or "",
                    "campaign_name": payload_name,
                    "target_type": target_type,
                })

    sync = preview.get("sync") or {}
    local_saved = False
    local_save_error = ""
    if created:
        with _AD_COVERAGE_LOCK:
            _AD_COVERAGE_CACHE.pop(req.shop_id, None)
        # 把新活动写回本地快照：下次打开或换页面回来，仍然能看到
        # 「刚刚创建，待同步确认」，不会因为没重新拉赛狐就消失。
        preview = adc.apply_copy_to_preview(preview, results)
        for res in results:
            if not res.get("success") or not res.get("new_campaign_id"):
                continue
            campaigns.append({
                "campaignId": res.get("new_campaign_id"),
                "name": res.get("campaign_name") or "",
                "state": "enabled",
            })
        try:
            sync = adcs.save_snapshot(
                str(shop.get("account_id") or ""), req.shop_id,
                start_date, end_date, preview, _ad_copy_campaign_names(campaigns),
                ttl_seconds=_AD_COPY_LOCAL_TTL,
            )
            sync["source"] = "local_update"
            preview.setdefault("sync", {}).update(sync)
            local_saved = True
        except Exception as exc:  # noqa: BLE001 - 广告已经建好，不能因为落盘失败报复制失败
            local_save_error = str(exc)
    return {
        "ok": True,
        "shop_id": req.shop_id,
        "created": created,
        "succeeded": created,
        "failed": len(failures),
        "total": len(results),
        "results": results,
        "failures": failures,
        "sync": sync,
        "local_saved": local_saved,
        "local_save_error": local_save_error,
    }


# 赛狐枚举 → Bulk 文案（自动广告页用的下拉值）
_AUTO_BULK_STRATEGY = {v: k for k, v in _AUTO_STRATEGY_MAP.items()}


def _manual_strategy_of(raw: Any, fallback: str = "legacyForSales") -> str:
    """把活动级 / 页面传入的竞价策略归一成赛狐枚举，缺省仅降低（v2.30）。"""
    s = str(raw or "").strip()
    if s in _AUTO_STRATEGY_MAP:
        return _AUTO_STRATEGY_MAP[s]
    if s in _AUTO_BULK_STRATEGY:
        return s
    return fallback or "legacyForSales"


def _ad_copy_record_auto_ad(
    shop_id: str,
    start_date: str,
    end_date: str,
    parent_sku: str,
    campaign_name: str,
    campaign_id: str,
    **extra: Any,
) -> bool:
    """把刚创建的自动广告写回本地快照（v2.24）。

    出单页默认读本地快照，如果不写回，用户刷新页面就看不到刚开的广告，
    容易重复开第二条。写回后标记「刚刚创建，待同步确认」，与复制广告一致。
    """
    if not (start_date and end_date):
        return False
    shop = db.get_shop(shop_id)
    if not shop:
        return False
    account_id = str(shop.get("account_id") or "")
    snap = adcs.load_snapshot(account_id, shop_id, start_date, end_date)
    if not snap:
        return False

    preview = snap.get("preview") or {}
    campaigns = snap.get("campaigns") or []
    rows = preview.get("rows") or []
    row = next(
        (r for r in rows if str(r.get("parent_sku") or "") == parent_sku), None
    )
    if row is None:
        return False

    stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    row.setdefault("campaigns", []).append({
        "campaign_id": campaign_id or f"pending_auto_{stamp}",
        "name": campaign_name,
        "state": "enabled",
        "state_label": "刚刚创建",
        "serving_status": "",
        "serving_name": "",
        "targeting_type": "auto",
        "campaign_type": "auto",
        "strategy": str(extra.get("strategy") or "manual"),
        "daily_budget": str(extra.get("daily_budget") or "100"),
        "default_bid": str(extra.get("default_bid") or "25"),
        "portfolio_id": str(extra.get("portfolio_id") or ""),
        "start_date": "",
        "end_date": "",
        "campaign_site": str(extra.get("campaign_site") or "amazonAll"),
        "placement_top": "0",
        "placement_product_page": "0",
        "placement_rest_of_search": "0",
        "placement_business": "0",
        "keywords": [],
        "targetings": [],
        "auto_bids": [1, 2, 3, 4],
        "products": [],
        "performance": {
            "impressions": 0, "clicks": 0, "ad_cost": 0, "ad_orders": 0,
            "ad_sales": 0, "ctr": 0, "cpc": 0, "acos": 0, "roas": 0,
        },
        "config_note": "刚刚创建的自动广告，等待同步确认",
        "type_label": "自动",
        "keyword_count": 0,
        "targeting_count": 0,
        "auto_bid_count": 4,
        "product_count": int(extra.get("product_count") or 0),
        "selected": False,
        "copied": False,
        "just_created": True,
        "pending_verify": True,
    })

    items = row.get("campaigns") or []
    row["campaign_count"] = len(items)
    row["enabled_count"] = sum(1 for c in items if c.get("state") == "enabled")
    row["paused_count"] = sum(1 for c in items if c.get("state") == "paused")
    row.update(adc.ad_count_tier(len(items)))

    summary = preview.setdefault("summary", {})
    summary["campaigns"] = sum(len(r.get("campaigns") or []) for r in rows)
    summary["tiers"] = {
        tier: sum(1 for r in rows if r.get("tier") == tier)
        for tier in ("none", "low", "mid", "high")
    }

    if campaign_id:
        campaigns.append({
            "campaignId": campaign_id, "name": campaign_name, "state": "enabled",
        })
    sync = preview.setdefault("sync", {})
    sync["pending_verify"] = int(sync.get("pending_verify") or 0) + 1
    sync["local_update_count"] = int(sync.get("local_update_count") or 0) + 1
    sync["local_update_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    adcs.save_snapshot(
        account_id, shop_id, start_date, end_date, preview,
        _ad_copy_campaign_names(campaigns), ttl_seconds=_AD_COPY_LOCAL_TTL,
    )
    return True


@app.post("/api/ad-copy/create-auto-ad")
def create_ad_copy_auto_ad(req: AdCopyAutoAdRequest):
    """给单个出单父体一键开自动广告（复用自动广告的接口直推链路）。

    和「自动广告 → 接口创建」完全同一套规则：一个父体一个活动，
    挂该父体全部子体，自动 4 组竞价（紧密 / 宽泛 / 同类 / 关联）。
    区别只是活动名、预算、竞价策略等由出单页面直接传进来。
    """
    shop_id = str(req.shop_id or "").strip()
    if not shop_id:
        raise HTTPException(status_code=400, detail="请先选择店铺")
    parent_sku = str(req.parent_sku or "").strip()
    if not parent_sku:
        raise HTTPException(status_code=400, detail="请指定要开广告的父 SKU")

    shop = db.get_shop(shop_id)
    if not shop:
        raise HTTPException(status_code=404, detail=f"店铺不存在：{shop_id}")
    if not sf.has_valid_cookies():
        raise HTTPException(
            status_code=401,
            detail="赛狐 Cookie 未配置或已过期，请先在「同步与 Cookie 设置」导入登录态",
        )

    group = next(
        (g for g in db.get_products_grouped_by_parent(shop_id)
         if str(g.get("parent_sku") or "") == parent_sku),
        None,
    )
    if not group:
        raise HTTPException(
            status_code=400,
            detail=f"本地商品库没有父 SKU「{parent_sku}」，请先同步商品再开广告",
        )
    children = group.get("children") or []
    if not children:
        raise HTTPException(
            status_code=400,
            detail=f"父 SKU「{parent_sku}」没有可投放的子体（缺 MSKU / ASIN）",
        )

    def _num(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    product_name = str(group.get("product_name") or "商品").strip() or "商品"
    today_str = datetime.datetime.now().strftime("%Y%m%d")
    campaign_name = (
        str(req.campaign_name or "").strip()
        or f"{parent_sku}_{product_name}_自动_{today_str}"
    )
    daily_budget = _num(req.daily_budget, 100)
    if daily_budget <= 0:
        daily_budget = 100

    raw_strategy = str(req.strategy or "").strip()
    if raw_strategy in _AUTO_BULK_STRATEGY:          # 传的是赛狐枚举
        bulk_strategy = _AUTO_BULK_STRATEGY[raw_strategy]
    elif raw_strategy in _AUTO_STRATEGY_MAP:         # 传的是 Bulk 文案
        bulk_strategy = raw_strategy
    else:
        bulk_strategy = "Dynamic bids - down only"

    site = str(req.campaign_site or "amazonAll").strip()
    if site not in ("amazonAll", "amazonBusiness", "amazonHaul"):
        site = "amazonAll"

    result = create_auto_via_api(AutoAdCreateRequest(
        shop_id=shop_id,
        products=[{
            "parent_sku": parent_sku,
            "product_name": product_name,
            "campaign_name": campaign_name,
            "assigned_budget": daily_budget,
            "bid_close": _num(req.bid_close, 25),
            "bid_loose": _num(req.bid_loose, 20),
            "bid_substitutes": _num(req.bid_substitutes, 25),
            "bid_complements": _num(req.bid_complements, 20),
            "children": children,
        }],
        settings={
            "bidding_strategy": bulk_strategy,
            "default_bid": _num(req.default_bid, 25),
            "campaign_site": site,
            "placement_top_pct": _num(req.placement_top_pct, 0),
            "placement_rest_pct": _num(req.placement_rest_pct, 0),
            "placement_product_pct": _num(req.placement_product_pct, 0),
            "placement_business_pct": _num(req.placement_business_pct, 0),
            "bid_close": _num(req.bid_close, 25),
            "bid_loose": _num(req.bid_loose, 20),
            "bid_substitutes": _num(req.bid_substitutes, 25),
            "bid_complements": _num(req.bid_complements, 20),
            "portfolio_id": str(req.portfolio_id or ""),
            "include_targeting": bool(req.include_targeting),
            "include_placement": bool(req.include_placement),
        },
    ))

    first = (result.get("results") or [{}])[0]
    local_saved = False
    if first.get("success"):
        try:
            local_saved = _ad_copy_record_auto_ad(
                shop_id, req.start_date, req.end_date, parent_sku,
                campaign_name, str(first.get("campaign_id") or ""),
                daily_budget=daily_budget,
                default_bid=_num(req.default_bid, 25),
                strategy=_AUTO_STRATEGY_MAP.get(bulk_strategy, "manual"),
                campaign_site=site,
                portfolio_id=str(req.portfolio_id or ""),
                product_count=len(children),
            )
        except Exception:  # noqa: BLE001 - 广告已建好，落盘失败不影响本次结果
            local_saved = False
        with _AD_COVERAGE_LOCK:
            _AD_COVERAGE_CACHE.pop(shop_id, None)

    return {
        "ok": True,
        "shop_id": shop_id,
        "parent_sku": parent_sku,
        "campaign_name": campaign_name,
        "success": bool(first.get("success")),
        "campaign_id": str(first.get("campaign_id") or ""),
        "product_count": len(children),
        "daily_budget": daily_budget,
        "default_bid": _num(req.default_bid, 25),
        "strategy": bulk_strategy,
        "campaign_site": site,
        "errors": first.get("errors") or [],
        "summary": result.get("summary") or {},
        "results": result.get("results") or [],
        "local_saved": local_saved,
    }


# ===========================================================================
# v2.13 店铺日报（广告点击 / 会话 / 花费÷会话）
# ===========================================================================
class ShopDailySyncRequest(BaseModel):
    """同步请求。日期留空 = 最近 7 天（截止昨天）。"""

    start_date: str = ""
    end_date: str = ""
    account_ids: Optional[List[str]] = None


@app.post("/api/shop-daily/sync")
def sync_shop_daily(req: ShopDailySyncRequest):
    """拉取指定日期区间的店铺流量 / 广告数据并入库。"""
    today = datetime.date.today()
    end = req.end_date or (today - datetime.timedelta(days=1)).isoformat()
    start = req.start_date or (today - datetime.timedelta(days=7)).isoformat()
    try:
        return shop_daily.sync_range(start, end, req.account_ids)
    except ValueError as exc:
        raise HTTPException(400, f"日期格式应为 YYYY-MM-DD：{exc}")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"同步失败：{exc}")


@app.get("/api/shop-daily/table")
def shop_daily_table(month: str = "", include_empty: int = 0):
    """按月份返回「店铺 × 日期」表格数据（A→Z 排序）。"""
    try:
        return shop_daily.build_month_table(month, include_empty=bool(include_empty))
    except ValueError:
        raise HTTPException(400, "月份格式应为 YYYY-MM")


@app.get("/api/shop-daily/months")
def shop_daily_months():
    """库里已有数据的月份列表，供前端下拉。"""
    return {"ok": True, "months": shop_daily.available_months()}


# ===========================================================================
# v2.0 定时任务管理
# ===========================================================================
@app.get("/api/scheduler/status")
def scheduler_status():
    """获取定时任务状态（含当前计划配置、下次执行时间、上次运行结果）。"""
    return scheduler.get_scheduler_status()


@app.post("/api/scheduler/start")
def scheduler_start():
    """启动定时任务调度器。"""
    scheduler.start_scheduler()
    return {"ok": True, **scheduler.get_scheduler_status()}


@app.post("/api/scheduler/stop")
def scheduler_stop():
    """停止定时任务调度器。"""
    scheduler.stop_scheduler()
    return {"ok": True, "running": False, **scheduler.get_scheduler_status()}


@app.post("/api/scheduler/config")
def scheduler_save_config(payload: Dict[str, Any]):
    """保存同步计划（星期 / 小时 / 分钟 / 是否启用），立即生效并落盘。

    请求体示例::

        {
          "product_sync": {"enabled": true, "day_of_week": "mon", "hour": 3, "minute": 0},
          "search_sync":  {"enabled": true, "hour": 2, "minute": 0}
        }
    """
    try:
        status = scheduler.apply_config(payload)
        return {"ok": True, **status}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"保存同步计划失败：{exc}") from exc


@app.post("/api/scheduler/run-now/{job_key}")
def scheduler_run_now(job_key: str):
    """立即执行一次同步任务（后台线程，不阻塞请求）。

    ``job_key`` 取值：``product_sync``（商品同步）/ ``search_sync``（搜索词同步）。
    """
    result = scheduler.run_job_now(job_key)
    if not result.get("ok"):
        # 未知任务 400；正在运行中 409
        code = 409 if result.get("busy") else 400
        raise HTTPException(status_code=code, detail=result.get("message", "执行失败"))
    return result


# ===========================================================================
# 本地纯净名词词库管理（v1 兼容，保持不变）
# ===========================================================================
@app.post("/api/dictionary/import")
async def import_dictionary(file: UploadFile = File(...)):
    """导入 AI 清洗后的纯净中日对照 JSON 并持久化。"""
    try:
        content = await file.read()
        try:
            data = json.loads(content.decode("utf-8-sig"))
        except UnicodeDecodeError:
            data = json.loads(content.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("导入的词典格式必须为 JSON 对象键值对")
        result = noun_matcher.update_dictionary(data)
        return {
            "status": "success",
            "imported_count": result["imported"],
            "purged_keys": result["purged"],
            "total_count": result["total"],
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"词库导入失败: {exc}") from exc


@app.get("/api/dictionary/stats")
def get_dict_stats():
    return {"total_count": len(noun_matcher.dictionary)}


@app.get("/api/dictionary")
def get_dictionary():
    return {**noun_matcher.stats(), "entries": noun_matcher.list_entries()}


@app.get("/api/dictionary/export")
def export_dictionary():
    payload = json.dumps(noun_matcher.export_dictionary(), ensure_ascii=False, indent=2)
    return JSONResponse(
        content=json.loads(payload),
        headers={"Content-Disposition": "attachment; filename=ja_zh_dict.json"},
    )


@app.post("/api/dictionary")
def upsert_dictionary(entry: DictEntry):
    ja, zh = entry.ja.strip(), entry.zh.strip()
    if not ja or not zh:
        raise HTTPException(status_code=400, detail="日文词与中文词都不能为空")
    noun_matcher.upsert(ja, zh)
    return {"ok": True, "total_count": len(noun_matcher.dictionary)}


@app.delete("/api/dictionary")
def delete_dictionary(ja: str):
    if not noun_matcher.delete(ja):
        raise HTTPException(status_code=404, detail=f"词库中不存在：{ja}")
    return {"ok": True, "total_count": len(noun_matcher.dictionary)}


@app.post("/api/dictionary/reload")
def reload_dictionary():
    return {"ok": True, "total_count": noun_matcher.reload()}


@app.post("/api/dictionary/rematch")
def rematch_names(payload: RematchRequest):
    matched: Dict[str, str] = {}
    hit_skus: List[str] = []
    miss_skus: List[str] = []
    for item in payload.items:
        key = (item.key or item.parent_sku or "").strip()
        raw = (item.raw_name or "").strip()
        if not key or not raw:
            continue
        zh = noun_matcher.match_noun_only(raw)
        if zh:
            matched[key] = zh
            hit_skus.append(key)
        else:
            matched[key] = noun_matcher.match_first_noun(raw)
            miss_skus.append(key)
    return {
        "matched_names": matched,
        "hit_skus": hit_skus,
        "miss_skus": miss_skus,
        "matched_count": len(matched),
        "hit_count": len(hit_skus),
        "miss_count": len(miss_skus),
        "dict_total": len(noun_matcher.dictionary),
    }


class DictSuggestApply(BaseModel):
    """把勾选的词库建议写回词库。"""

    shop_id: str = ""
    entries: List[DictEntry] = []
    #: 顺便把商品库里已存的旧品名刷新掉（默认刷）
    refresh_names: bool = True


@app.get("/api/dictionary/suggest")
def suggest_dictionary(shop_id: str, refresh: int = 0, days: int = 60):
    """用广告活动名反哺词库：找缺词 / 疑似错词（v2.25）。

    活动名是运营手打的中文品名，等于一份「人工标注」，拿它跟词库结果对照，
    就能找出词库里没有的词、以及明显翻错的词。判定逻辑在
    :mod:`core.dict_learn`，这里只负责取数据。

    需要先能读到广告状态（会顺带拉到全店活动名），所以复用了覆盖率缓存；
    ``refresh=1`` 强制重拉。
    """
    from core import dict_learn

    shop_id = str(shop_id or "").strip()
    if not shop_id:
        raise HTTPException(status_code=400, detail="缺少 shop_id")

    products = db.get_products_by_shop(shop_id)
    if not products:
        return {"ok": False, "error": "本地库暂无该店铺商品，请先同步商品"}

    payload, cached = _load_coverage(shop_id, days=max(7, min(int(days or 60), 180)),
                                     refresh=bool(refresh))
    if not payload.get("ok"):
        return {
            "ok": False,
            "error": payload.get("error") or "广告状态读取失败，拿不到活动名",
            "coverage_cached": cached,
        }
    result = dict_learn.scan(products, payload.get("coverage") or {})
    return {
        "ok": True,
        "shop_id": shop_id,
        "coverage_cached": cached,
        "dict_total": len(noun_matcher.dictionary),
        **result,
    }


@app.post("/api/dictionary/suggest/apply")
def apply_dictionary_suggest(entry: DictSuggestApply):
    """导入勾选的词库建议，并按新词库刷新商品库里已存的品名。"""
    data: Dict[str, str] = {}
    for e in entry.entries or []:
        ja, zh = str(e.ja or "").strip(), str(e.zh or "").strip()
        if ja and zh and ja != zh:
            data[ja] = zh
    if not data:
        raise HTTPException(status_code=400, detail="没有可导入的词条")

    imported = noun_matcher.update_dictionary(data)

    updated = 0
    if entry.refresh_names and entry.shop_id:
        # 一个父体只认第一个能匹配出名字的子体，和 core.product_board.group_products
        # 的口径保持一致，否则父体名会在两个模块里对不上。
        mapping: Dict[str, str] = {}
        for row in db.get_products_by_shop(entry.shop_id):
            parent = str(row.get("parent_sku") or "").strip()
            raw = str(row.get("raw_title") or "").strip()
            if not parent or not raw or parent in mapping:
                continue
            zh = noun_matcher.match_noun_only(raw) or noun_matcher.match_first_noun(raw)
            if zh:
                mapping[parent] = zh
        updated = db.update_clean_zh_names(entry.shop_id, mapping)

    return {
        "ok": True,
        "imported": imported.get("imported", 0),
        "purged": imported.get("purged", []),
        "dict_total": imported.get("total", len(noun_matcher.dictionary)),
        "names_updated": updated,
    }


# ===========================================================================
# v2.17 财务核算与利润统计
# ===========================================================================
class FinanceCostRequest(BaseModel):
    """行内编辑保存。只传要改的字段，没传的不动。"""

    shop_id: str
    period_type: str = "month"
    period_key: str
    purchase_cost: Optional[float] = None
    shipping_cost: Optional[float] = None
    other_cost: Optional[float] = None
    remark: Optional[str] = None
    exchange_rate: Optional[float] = None


class FinanceRateRequest(BaseModel):
    period_type: str = "month"
    period_key: str
    currency: str = "JPY"
    rate: float
    apply_all: bool = True
    shop_ids: Optional[List[str]] = None


class FinanceSyncRequest(BaseModel):
    period_type: str = "month"
    period_key: str
    shop_ids: Optional[List[str]] = None


class FinanceTaxFormulaRequest(BaseModel):
    marketplace: str = "default"
    expression: str
    name: str = ""
    note: str = ""


#: 后台同步任务状态：{batch_id: {...}}。进程内即可，重启后从 finance_sync_log 查历史。
_FIN_SYNC_JOBS: Dict[str, Dict[str, Any]] = {}
_FIN_SYNC_LOCK = threading.Lock()
#: 结算周期下拉缓存（拉赛狐要几秒，10 分钟内不重复拉）
_FIN_PERIODS_CACHE: Dict[str, Dict[str, Any]] = {}


def _check_period(period_type: str, period_key: str) -> None:
    if period_type not in finance.PERIOD_TYPES:
        raise HTTPException(400, f"period_type 只能是 month / settlement：{period_type}")
    if not (period_key or "").strip():
        raise HTTPException(400, "缺少 period_key")
    if period_type == finance.PERIOD_SETTLEMENT:
        start, end = finance.parse_settlement_key(period_key)
        if not start:
            raise HTTPException(400, "结算周期的 period_key 应为 2026-11-17_2026-12-01")


@app.get("/api/finance/periods")
def finance_periods(period_type: str = "month", refresh: int = 0, months: int = 6):
    """周期下拉。

    - ``month``：最近 24 个月（带 ``has_data`` 标记，前端可自动落到有数据的月份）
    - ``settlement``：库里已有的周期 + **赛狐实时可选周期**（否则第一次用没得选）
    """
    if period_type not in finance.PERIOD_TYPES:
        raise HTTPException(400, "period_type 只能是 month / settlement")
    if period_type == finance.PERIOD_MONTH:
        return {"ok": True, "period_type": period_type,
                "periods": finance.list_periods(period_type)}

    cached = _FIN_PERIODS_CACHE.get("settlement")
    if cached and not refresh and time.time() - cached["ts"] < 600:
        return {"ok": True, "period_type": period_type, "periods": cached["data"],
                "cached": True}

    local = finance.list_periods("settlement")
    remote: List[Dict[str, Any]] = []
    error = ""
    try:
        today = datetime.date.today()
        start = (today - datetime.timedelta(days=31 * max(1, min(months, 24)))).isoformat()
        remote = finance_sync.fetch_available_periods(start, today.isoformat())
    except Exception as exc:  # noqa: BLE001 - 拉不到就只给库里的，不报错
        error = str(exc)[:200]

    merged: Dict[str, Dict[str, Any]] = {p["period_key"]: dict(p) for p in remote}
    for p in local:
        item = merged.setdefault(p["period_key"], dict(p))
        item["in_db"] = True
        item.setdefault("shops", p.get("shops") or 0)
    periods = sorted(merged.values(), key=lambda x: x.get("start") or "", reverse=True)
    _FIN_PERIODS_CACHE["settlement"] = {"ts": time.time(), "data": periods}
    return {"ok": True, "period_type": period_type, "periods": periods,
            "error": error, "cached": False}


@app.get("/api/finance/rows")
def finance_rows(period_type: str = "month", period_key: str = "",
                 shop_ids: str = ""):
    """核算主表 + 合计 + KPI。"""
    _check_period(period_type, period_key)
    ids = [x.strip() for x in (shop_ids or "").split(",") if x.strip()]
    rows = finance.list_rows(period_type, period_key, ids)
    start, end = (period_key, finance._month_end(period_key)) \
        if period_type == finance.PERIOD_MONTH else finance.parse_settlement_key(period_key)
    rate = finance.get_rate(period_type, period_key,
                            rows[0].get("currency") if rows else "JPY")
    return {
        "ok": True,
        "period_type": period_type,
        "period_key": period_key,
        "period": {"start": start, "end": end},
        "rate": rate,
        "rows": rows,
        "total": finance.summarize(rows),
        "tax_formula": finance.get_tax_formula(
            rows[0].get("marketplace") if rows else "")[0],
    }


@app.post("/api/finance/costs")
def finance_save_costs(req: FinanceCostRequest):
    """行内编辑保存（失焦即存）。返回重算后的整行，前端直接替换。"""
    _check_period(req.period_type, req.period_key)
    values = req.dict(exclude_none=True)
    for key in ("shop_id", "period_type", "period_key"):
        values.pop(key, None)
    if not values:
        raise HTTPException(400, "没有要保存的字段")
    row = finance.update_costs(req.shop_id, req.period_type, req.period_key, values)
    if row is None:
        raise HTTPException(404, "该店铺在该周期还没有数据，请先同步")
    return {"ok": True, "row": row}


@app.post("/api/finance/rate")
def finance_save_rate(req: FinanceRateRequest):
    """设置周期汇率；apply_all=True 时刷到该周期所有行。"""
    _check_period(req.period_type, req.period_key)
    if req.rate is None or req.rate <= 0:
        raise HTTPException(400, "汇率必须大于 0")
    n = finance.set_rate(req.period_type, req.period_key, req.currency,
                         float(req.rate), apply_all=req.apply_all,
                         shop_ids=req.shop_ids)
    return {"ok": True, "updated": n, "rate": req.rate}


@app.post("/api/finance/sync")
def finance_sync_start(req: FinanceSyncRequest):
    """一键批量同步。后台跑，立刻返回 batch_id，用 /api/finance/sync/{id} 查进度。"""
    _check_period(req.period_type, req.period_key)
    batch_id = uuid.uuid4().hex[:12]
    with _FIN_SYNC_LOCK:
        _FIN_SYNC_JOBS[batch_id] = {
            "batch_id": batch_id, "status": "running",
            "period_type": req.period_type, "period_key": req.period_key,
            "total": 0, "done": 0, "ok": 0, "failed": 0,
            "results": [], "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
        }

    def _run() -> None:
        try:
            out = finance_sync.sync_period(req.period_type, req.period_key,
                                           req.shop_ids, batch_id=batch_id)
            with _FIN_SYNC_LOCK:
                _FIN_SYNC_JOBS[batch_id].update({
                    "status": "done", "total": out["total"], "done": out["total"],
                    "ok": out["ok"], "failed": out["failed"],
                    "skipped": out.get("skipped", 0),
                    "no_data": out.get("no_data", 0),
                    "results": out["results"],
                })
        except Exception as exc:  # noqa: BLE001 - 后台任务不能把异常抛给 HTTP
            with _FIN_SYNC_LOCK:
                _FIN_SYNC_JOBS[batch_id].update({"status": "failed",
                                                 "error": str(exc)[:300]})

    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "batch_id": batch_id}


@app.get("/api/finance/sync/{batch_id}")
def finance_sync_status(batch_id: str):
    """查同步进度：内存里有就用内存，进程重启过就查日志表。"""
    with _FIN_SYNC_LOCK:
        job = _FIN_SYNC_JOBS.get(batch_id)
        if job:
            return {"ok": True, **job}
    logged = finance_sync.latest_batch_status(batch_id)
    if logged["items"]:
        return {"ok": True, "batch_id": batch_id, "status": "done",
                "from_log": True, **logged}
    raise HTTPException(404, "找不到该批次")


@app.post("/api/finance/sync/retry")
def finance_sync_retry(req: FinanceSyncRequest):
    """单店重试（同步接口的子集，前端在失败行上点「重试」）。"""
    _check_period(req.period_type, req.period_key)
    if not req.shop_ids:
        raise HTTPException(400, "请指定要重试的店铺")
    out = finance_sync.sync_period(req.period_type, req.period_key, req.shop_ids)
    return {"ok": out["ok"] > 0, **out}


@app.get("/api/finance/tax-formula")
def finance_get_tax_formula(marketplace: str = ""):
    """读税局口径。给了 marketplace 就优先返回该站点的配置。"""
    expr, name = finance.get_tax_formula(marketplace)
    return {"ok": True, "marketplace": marketplace or "default",
            "expression": expr, "name": name,
            "fields": list(finance.FORMULA_FIELDS)}


@app.post("/api/finance/tax-formula")
def finance_save_tax_formula(req: FinanceTaxFormulaRequest):
    """保存税局口径。表达式非法（字段不认识）直接 400，不会存进去。"""
    try:
        finance.save_tax_formula(req.marketplace, req.expression, req.name, req.note)
    except finance.FormulaError as exc:
        raise HTTPException(400, f"表达式不合法：{exc}")
    return {"ok": True}


@app.get("/api/finance/details")
def finance_details(shop_id: str, period_type: str = "month", period_key: str = ""):
    """单店明细：钱是怎么构成的（收入/佣金/广告费/税金逐项）。"""
    _check_period(period_type, period_key)
    return {"ok": True, "shop_id": shop_id,
            "items": finance.get_details(shop_id, period_type, period_key)}


@app.get("/api/finance/export")
def finance_export(period_type: str = "month", period_key: str = "",
                   shop_ids: str = ""):
    """导出当前视图为 CSV（带 BOM，Excel 直接打开不乱码）。"""
    _check_period(period_type, period_key)
    ids = [x.strip() for x in (shop_ids or "").split(",") if x.strip()]
    rows = finance.list_rows(period_type, period_key, ids)
    total = finance.summarize(rows)

    header = ["店铺", "币种", "周期起", "周期止", "结算ID", "销售额", "退款", "支出合计",
              "平台佣金", "广告费", "其他杂费", "税金", "净回款", "汇率",
              "回款(RMB)", "采购成本", "运费", "其他线下", "净利润(RMB)", "利润率",
              "税局申报额", "卖货起", "卖货止", "备注", "同步状态"]
    lines = [",".join(header)]
    for r in rows:
        lines.append(",".join(_csv_cell(x) for x in (
            r.get("shop_name"), r.get("currency"), r.get("period_start"),
            r.get("period_end"), r.get("settlement_id"), r.get("gross_sales"),
            r.get("refunds"), r.get("expense_total"), r.get("selling_fees"),
            r.get("ad_spend"), r.get("other_fees"), r.get("tax_amount"),
            r.get("net_proceeds"), r.get("exchange_rate"), r.get("net_rmb"),
            r.get("purchase_cost"), r.get("shipping_cost"), r.get("other_cost"),
            r.get("profit_rmb"),
            f"{float(r['profit_rate']) * 100:.2f}%" if r.get("profit_rate") is not None else "",
            r.get("tax_base"), r.get("sale_date_start"), r.get("sale_date_end"),
            r.get("remark"), r.get("sync_status"),
        )))
    lines.append(",".join(_csv_cell(x) for x in (
        "合计", "", "", "", "", total["gross_sales"], total["refunds"],
        total["expense_total"], "", "", "", total["tax_base"], total["net_proceeds"],
        "", total["net_rmb"], "", "", "", total["profit_rmb"],
        f"{float(total['profit_rate']) * 100:.2f}%" if total.get("profit_rate") else "",
        total["tax_base"], "", "", "", "",
    )))
    body = "\r\n".join(lines) + "\r\n"
    filename = f"finance_{period_type}_{period_key}.csv".replace(" ", "")
    return Response(
        content=body.encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _csv_cell(val: Any) -> str:
    """CSV 单元格：含逗号/引号/换行时加引号。"""
    s = "" if val is None else str(val)
    if any(c in s for c in (",", '"', "\n", "\r")):
        return '"' + s.replace('"', '""') + '"'
    return s


# ===========================================================================
# 财务核算 v2.18：月度利润 + 结算对账（两张独立表，互不覆盖）
# ---------------------------------------------------------------------------
# 月度利润走 finAmz/shopSummary（严格自然月），结算对账走 settlementSummary
# （一张结算单一行）。旧的 /api/finance/* 保留不动，前端切换过来后再清理。
# ===========================================================================
class FinV2MonthManualRequest(BaseModel):
    shop_id: str
    month: str
    exchange_rate: Optional[float] = None
    purchase_cost: Optional[float] = None
    shipping_cost: Optional[float] = None
    other_cost: Optional[float] = None
    remark: Optional[str] = None


class FinV2MonthRateRequest(BaseModel):
    month: str
    rate: float
    currency: str = "JPY"
    apply_all: bool = True


class FinV2SyncMonthRequest(BaseModel):
    month: str
    shop_ids: List[str] = []


class FinV2SettlementManualRequest(BaseModel):
    shop_id: str
    settlement_id: str
    actual_rate: Optional[float] = None
    actual_rmb: Optional[float] = None
    reconcile_status: Optional[str] = None
    remark: Optional[str] = None


class FinV2SyncSettlementRequest(BaseModel):
    start: str
    end: str
    time_type: str = "settlementStartTime"
    shop_ids: List[str] = []


def _fin_v2_ids(shop_ids: str) -> List[str]:
    return [x.strip() for x in (shop_ids or "").split(",") if x.strip()]


@app.get("/api/finance/v2/month-keys")
def fin_v2_month_keys():
    """可选月份（带 has_data），前端首次打开自动落到最近有数据的月份。"""
    return {"ok": True, "months": finance2.list_month_keys()}


@app.get("/api/finance/v2/months")
def fin_v2_months(month: str = "", shop_ids: str = "", include_tax: bool = False):
    """一个月度下的所有店铺行。"""
    if not month:
        return {"ok": False, "error": "缺少 month"}
    ids = _fin_v2_ids(shop_ids)
    rows = finance2.list_months(month, ids, include_tax)
    return {"ok": True, "month": month, "rows": rows,
            "total": finance2.summarize_months(rows)}


@app.post("/api/finance/v2/month/manual")
def fin_v2_month_manual(req: FinV2MonthManualRequest):
    """行内编辑：只更新传进来的字段，没传的保持原样。"""
    values = req.model_dump(exclude_none=True)
    values.pop("shop_id", None)
    values.pop("month", None)
    if not values:
        return {"ok": False, "error": "没有要更新的字段"}
    res = finance2.update_month_manual(req.shop_id, req.month, values)
    if not res.get("ok"):
        return res
    rows = finance2.list_months(req.month, [req.shop_id])
    return {"ok": True, "row": rows[0] if rows else None,
            "total": finance2.summarize_months(finance2.list_months(req.month))}


@app.post("/api/finance/v2/month/rate")
def fin_v2_month_rate(req: FinV2MonthRateRequest):
    """设置本月记账汇率；apply_all 时刷到该月所有行。"""
    n = finance2.set_month_rate(req.month, req.rate, req.currency, req.apply_all)
    rows = finance2.list_months(req.month)
    return {"ok": True, "updated": n, "rows": rows,
            "total": finance2.summarize_months(rows)}


@app.post("/api/finance/v2/sync/month")
def fin_v2_sync_month(req: FinV2SyncMonthRequest):
    """按自然月同步。逐店显式传 shop_id（传空数组赛狐会返回别的店）。"""
    if not req.month:
        return {"ok": False, "error": "缺少 month"}
    res = finance_sync2.sync_month(req.month, req.shop_ids)
    rows = finance2.list_months(req.month)
    res["rows"] = rows
    res["total"] = finance2.summarize_months(rows)
    return res


@app.get("/api/finance/v2/settlements")
def fin_v2_settlements(start: str = "", end: str = "",
                       time_type: str = "settlementStartTime", shop_ids: str = ""):
    """结算单列表。time_type 支持 settlementStartTime / transferTime / settlementEndTime。"""
    if not start or not end:
        return {"ok": False, "error": "缺少 start / end"}
    ids = _fin_v2_ids(shop_ids)
    rows = finance2.list_settlements(start, end, time_type, ids)
    return {"ok": True, "start": start, "end": end, "time_type": time_type,
            "rows": rows, "total": finance2.summarize_settlements(rows)}


@app.post("/api/finance/v2/settlement/manual")
def fin_v2_settlement_manual(req: FinV2SettlementManualRequest):
    values = req.model_dump(exclude_none=True)
    values.pop("shop_id", None)
    values.pop("settlement_id", None)
    if not values:
        return {"ok": False, "error": "没有要更新的字段"}
    res = finance2.update_settlement_manual(req.shop_id, req.settlement_id, values)
    return res


@app.post("/api/finance/v2/sync/settlements")
def fin_v2_sync_settlements(req: FinV2SyncSettlementRequest):
    if not req.start or not req.end:
        return {"ok": False, "error": "缺少 start / end"}
    res = finance_sync2.sync_settlements(req.start, req.end, req.time_type, req.shop_ids)
    rows = finance2.list_settlements(req.start, req.end, req.time_type)
    res["rows"] = rows
    res["total"] = finance2.summarize_settlements(rows)
    return res


@app.get("/api/finance/v2/board")
def fin_v2_board(start: str = "", end: str = ""):
    """顶部资金勾稽条：在途资金 = 未结算净收入 + 延迟交易金额。"""
    if not start or not end:
        return {"ok": False, "error": "缺少 start / end"}
    return finance_sync2.board_summary(start, end)


@app.post("/api/finance/v2/migrate")
def fin_v2_migrate():
    """把旧表的手动成本搬到月度表（幂等，已存在的不覆盖）。"""
    return {"ok": True, **finance2.migrate_legacy_costs()}


@app.get("/api/finance/v2/export/months")
def fin_v2_export_months(month: str = "", shop_ids: str = ""):
    if not month:
        return {"ok": False, "error": "缺少 month"}
    rows = finance2.list_months(month, _fin_v2_ids(shop_ids))
    total = finance2.summarize_months(rows)
    header = ["店铺", "月份", "币种", "销售额", "退款", "净销售额", "税费", "平台佣金",
              "广告费", "其他杂费", "平台净收入", "汇率", "净收入(¥)", "采购成本(¥)",
              "运费(¥)", "其他线下(¥)", "净利润(¥)", "利润率", "开票金额", "备注", "状态"]
    lines = [",".join(header)]
    for r in rows:
        lines.append(",".join(_csv_cell(x) for x in (
            r.get("shop_name"), r.get("biz_month"), r.get("currency"),
            r.get("gross_sales"), r.get("refunds"), r.get("net_sales"),
            r.get("sales_tax"), r.get("commission"), r.get("ad_spend"),
            r.get("other_fees"), r.get("net_revenue"), r.get("exchange_rate"),
            r.get("net_revenue_rmb"), r.get("purchase_cost"), r.get("shipping_cost"),
            r.get("other_cost"), r.get("profit_rmb"),
            f"{float(r['profit_rate']) * 100:.2f}%" if r.get("profit_rate") is not None else "",
            r.get("invoice_amount"), r.get("remark"), r.get("sync_status"),
        )))
    lines.append(",".join(_csv_cell(x) for x in (
        "合计", month, "", total["gross_sales"], total["refunds"], total["net_sales"],
        total["sales_tax"], total["commission"], total["ad_spend"], total["other_fees"],
        total["net_revenue"], "", total["net_revenue_rmb"], total["purchase_cost"],
        total["shipping_cost"], total["other_cost"], total["profit_rmb"],
        f"{float(total['profit_rate']) * 100:.2f}%" if total.get("profit_rate") is not None else "",
        total["invoice_amount"], "", "",
    )))
    body = "\r\n".join(lines) + "\r\n"
    return Response(
        content=body.encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="profit_{month}.csv"'},
    )


@app.get("/api/finance/v2/export/settlements")
def fin_v2_export_settlements(start: str = "", end: str = "",
                              time_type: str = "settlementStartTime", shop_ids: str = ""):
    if not start or not end:
        return {"ok": False, "error": "缺少 start / end"}
    rows = finance2.list_settlements(start, end, time_type, _fin_v2_ids(shop_ids))
    total = finance2.summarize_settlements(rows)
    header = ["店铺", "账户类型", "Settlement ID", "结算起", "结算止", "周期状态",
              "期初余额", "本期销售额", "退款", "支出", "本期净收入", "预留金额(推算)",
              "应转账金额", "期末余额", "转账状态", "实际转账日",
              "实际汇率", "实际到账(¥)", "核销状态", "备注"]
    lines = [",".join(header)]
    for r in rows:
        lines.append(",".join(_csv_cell(x) for x in (
            r.get("shop_name"), r.get("account_type_str"), r.get("settlement_id"),
            r.get("period_start"), r.get("period_end"), r.get("processing_status_str"),
            r.get("beginning_balance"), r.get("gross_sales"), r.get("refunds"),
            r.get("expenditure"), r.get("net_income"), r.get("reserve_amount"),
            r.get("transfer_amount"), r.get("ending_balance"),
            r.get("transfer_status_str"), r.get("transfer_date"),
            r.get("actual_rate"), r.get("actual_rmb"),
            finance2.RECONCILE_LABELS.get(r.get("reconcile_status") or "pending", ""),
            r.get("remark"),
        )))
    lines.append(",".join(_csv_cell(x) for x in (
        "合计", "", "", "", "", "",
        total["beginning_balance"], total["gross_sales"], total["refunds"],
        total["expenditure"], total["net_income"], total["reserve_amount"],
        total["transfer_amount"], "", "", "", "", total["actual_rmb"], "", "",
    )))
    body = "\r\n".join(lines) + "\r\n"
    return Response(
        content=body.encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="settlement_{start}_{end}.csv"'},
    )



# ===========================================================================
# v2.28 出单驱动 · 手动类目投放
# ===========================================================================
def _cat_period(start: str = "", end: str = "") -> tuple:
    """缺省统计区间：近 30 天（含今天）。"""
    s = str(start or "").strip()
    e = str(end or "").strip()
    if not e:
        e = datetime.date.today().isoformat()
    if not s:
        try:
            d = datetime.date.fromisoformat(e)
        except ValueError:
            d = datetime.date.today()
            e = d.isoformat()
        s = (d - datetime.timedelta(days=29)).isoformat()
    return s, e


def _cat_cached_coverage(shop_id: str):
    """只读本地缓存（内存 + 磁盘快照），绝不主动打赛狐。"""
    now = time.time()
    with _AD_COVERAGE_LOCK:
        cached = _AD_COVERAGE_CACHE.get(shop_id)
    if cached and now - cached["ts"] < _AD_COVERAGE_TTL:
        data = cached.get("data") or {}
        if data.get("ok"):
            return data.get("coverage") or {}, True
    disk = _cov_disk_get(shop_id)
    if disk and disk.get("ok"):
        with _AD_COVERAGE_LOCK:
            _AD_COVERAGE_CACHE[shop_id] = {"ts": now, "data": disk}
        return disk.get("coverage") or {}, True
    return None, False


@app.get("/api/category-ads/overview")
def category_ads_overview(
    shop_id: str,
    start: str = "",
    end: str = "",
    with_ads: int = 0,
    refresh: int = 0,
):
    """出单类目投放主表数据（默认只读本地，不拉赛狐）。

    - 出单量读本地 ``category_sales_cache``（没有缓存时 qty=None → 前端显示「—」）
    - ``with_ads=0``：广告状态 / 活动索引只读缓存，进页面秒开
    - ``with_ads=1``：补齐广告状态与「已投放类目」索引（走 10 分钟缓存，
      没有缓存才打赛狐；``refresh=1`` 强制重拉）
    """
    start, end = _cat_period(start, end)
    shop = db.get_shop(shop_id) or {}
    if not shop:
        return {
            "ok": False,
            "shop_id": shop_id,
            "range": {"start": start, "end": end},
            "error": f"本地库没有店铺 {shop_id}，请先同步商品",
            "cache": {"exists": False},
            "rows": [],
            "total": 0,
            "ads": {"with_ads": False, "coverage_ready": False,
                    "campaign_index_ready": False, "campaign_count": 0, "error": ""},
        }

    cov = None
    cov_error = ""
    if with_ads:
        payload, _cached = _load_coverage(shop_id, days=60, refresh=bool(refresh))
        if payload.get("ok"):
            cov = payload.get("coverage") or {}
        else:
            cov_error = payload.get("error") or "广告状态读取失败"
    else:
        cov, _has_cov = _cat_cached_coverage(shop_id)

    idx = cat_ads.get_campaign_index(
        shop_id,
        refresh=bool(refresh and with_ads),
        cached_only=not bool(with_ads),
    )
    if with_ads and not idx.get("ok") and idx.get("error"):
        cov_error = cov_error or idx["error"]

    data = cat_ads.build_overview_rows(
        shop_id,
        start,
        end,
        coverage=cov,
        manual_by_parent=idx.get("manual_by_parent") or {},
        manual_enabled_counts=idx.get("manual_enabled_counts") or {},
    )
    if not data.get("rows") and not db.get_products_by_shop(shop_id):
        data["error"] = "本地库暂无该店铺商品，请先到「同步与设置」同步商品"
    data["ads"] = {
        "with_ads": bool(with_ads),
        "coverage_ready": cov is not None,
        "campaign_index_ready": bool(idx.get("ok")),
        "campaign_count": int(idx.get("count") or 0),
        "campaign_names": idx.get("names") or [],
        "error": cov_error,
    }
    return data


@app.post("/api/category-ads/sync-sales")
def category_ads_sync_sales(req: CategoryAdsSalesSyncRequest):
    """手动更新出单数据（按店铺 + 区间写入本地持久化缓存）。"""
    try:
        return cat_ads.sync_sales(req.shop_id, req.start, req.end)
    except cat_ads.ShopAccessError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"更新出单数据失败：{exc}")


@app.post("/api/category-ads/suggest")
def category_ads_suggest(req: CategoryAdsSuggestRequest):
    """批量拉取建议类目（代表子体 ASIN 优先出单最高 / 在售）。"""
    try:
        return cat_ads.fetch_suggestions(
            req.shop_id, req.parent_skus, req.start, req.end
        )
    except cat_ads.ShopAccessError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"拉取建议类目失败：{exc}")


@app.post("/api/category-ads/search-category")
def category_ads_search_category(req: CategoryAdsSearchRequest):
    """手动搜索类目（补充建议列表里没有的类目）。"""
    try:
        return cat_ads.search_categories(
            req.shop_id, req.keyword, page_no=req.page_no, page_size=req.page_size
        )
    except cat_ads.ShopAccessError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"搜索类目失败：{exc}")


@app.post("/api/category-ads/create")
def category_ads_create(req: CategoryAdsCreateRequest):
    """接口直接创建手动类目活动（1 类目 = 1 独立活动）。

    前端按条提交，每返回一条就能刷新进度；冲突项（同名 / 已投放同类目 /
    缺参数）直接判失败不调用赛狐。
    """
    if not req.items:
        raise HTTPException(status_code=400, detail="没有要创建的活动")
    try:
        return cat_ads.create_campaigns(
            req.shop_id,
            req.items,
            portfolio_id=req.portfolio_id,
            strategy=req.strategy or "legacyForSales",
            refresh_index=bool(req.refresh_index),
        )
    except cat_ads.ShopAccessError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"创建类目活动失败：{exc}")


@app.post("/api/category-ads/export-bulk")
def category_ads_export_bulk(req: CategoryAdsExportRequest):
    """导出类目投放 Bulk Excel（复用 generate_manual_keyword_bulk 的类目行）。"""
    if not req.campaigns:
        raise HTTPException(status_code=400, detail="没有可导出的类目活动")
    try:
        buffer = generate_manual_keyword_bulk(req.campaigns, req.settings or {})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"生成 Bulk 失败：{exc}")
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": "attachment; filename=amazon_bulk_ads_manual_category.xlsx"
        },
    )


@app.post("/api/category-ads/refresh-ads")
def category_ads_refresh_ads(req: CategoryAdsRefreshAdsRequest):
    """强制刷新广告状态 + 活动名索引（「刷新广告状态」按钮用）。"""
    shop = db.get_shop(req.shop_id) or {}
    if not shop:
        raise HTTPException(status_code=404, detail=f"本地库没有店铺 {req.shop_id}")
    cat_ads.clear_campaign_cache(req.shop_id)
    with _AD_COVERAGE_LOCK:
        _AD_COVERAGE_CACHE.pop(req.shop_id, None)
    payload, _cached = _load_coverage(req.shop_id, days=60, refresh=bool(req.refresh))
    idx = cat_ads.get_campaign_index(req.shop_id, refresh=bool(req.refresh))
    return {
        "ok": True,
        "shop_id": req.shop_id,
        "coverage_ok": bool(payload.get("ok")),
        "coverage_error": payload.get("error") or "",
        "campaign_ok": bool(idx.get("ok")),
        "campaign_count": int(idx.get("count") or 0),
        "campaign_names": idx.get("names") or [],
        "campaign_error": idx.get("error") or "",
        "manual_by_parent": idx.get("manual_by_parent") or {},
        "manual_enabled_counts": idx.get("manual_enabled_counts") or {},
    }


# ===========================================================================
# 每周预筛队列（只读，不改广告，v2.31）
# ===========================================================================
@app.get("/api/weekly-queue")
def get_weekly_queue(shop_id: str = "", days: int = 14, attribution_days: int = 3,
                     limit: int = 20, target_acos: float = 0, margin: float = 0.25,
                     enrich: int = 0, refresh: int = 0, budget: float = 800.0):
    """按 SOP v2.1 阈值生成每周待人工审批清单（只读，不改任何广告）。

    - ``shop_id`` 留空 = 全部店铺
    - ``days`` 数据窗口天数（默认 14），``attribution_days`` 剔除最近 N 天归因期（默认 3）
    - ``limit`` 每类最多返回条数（默认 20，最大 200），``total`` 始终是完整条数
    - ``target_acos`` 可选覆盖目标 ACOS（0 = 按毛利率自动算），``margin`` 估算毛利用的毛利率
    - ``enrich=1`` 后端按需调用西柚 MCP 补全候选清单（翻译 / 搜索量 / FBM 胜率），落库缓存
    - ``refresh=1`` 强制重新拉取活动报表与近 30 天产品报表
    """
    try:
        res = weekly_queue.build_queue(
            shop_id=(shop_id or "").strip(),
            days=days,
            attribution_days=attribution_days,
            limit=limit,
            target_acos=(target_acos if target_acos and target_acos > 0 else None),
            margin=(margin if margin and margin > 0 else 0.25),
            refresh_reports=bool(refresh),
        )
        if enrich and res.get("ok"):
            weekly_queue.enrich_with_xiyou(
                res, run_budget=(budget if budget and budget > 0 else 800.0),
            )
        return res
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "readonly": True, "error": str(exc)}


@app.get("/api/attack-queue")
def get_attack_queue(shop_id: str = "", enrich: int = 1, refresh: int = 0, budget: float = 2500.0):
    """SOP 第 1~2 步进攻队列（只读待建清单，不创建任何广告）：A1 Exact 拓词 + A2 ASIN 截留。"""
    try:
        return attack_queue.build_attack(
            shop_id=(shop_id or "").strip(),
            refresh_reports=bool(refresh),
            enable_xiyou=bool(enrich),
            run_budget=(budget if budget and budget > 0 else 2500.0),
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "readonly": True, "error": str(exc)}


@app.get("/api/xiyou/quota")
def get_xiyou_quota():
    """查询西柚 MCP 剩余额度（免费接口，10 分钟缓存）+ 本地用量统计。"""
    try:
        from core import xiyou_client as xc
        conn = db.get_conn()
        cli = xc.XiyouClient(conn)
        res = cli.quota_remote()
        return {
            "ok": bool(res.get("ok")),
            "remote": res.get("data") if res.get("ok") else None,
            "error": res.get("error") or "",
            "local_usage": xc.usage_summary(conn),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


# ===========================================================================
# 广告工具箱（只读，v2.33）：一键优化词库 / 给产品找 FBM 词 & 开广告 / 反查竞品
# ===========================================================================
@app.get("/toolbox")
def toolbox_page():
    """极简广告工具箱单页（3 个入口 + 右上角高级/审计抽屉）。"""
    p = os.path.join(STATIC_DIR, "toolbox.html")
    if not os.path.exists(p):
        raise HTTPException(status_code=404, detail="工具箱页面尚未生成")
    return FileResponse(p, media_type="text/html; charset=utf-8")


@app.get("/api/toolbox/options")
def toolbox_options(shop_id: str = ""):
    """工具箱下拉数据：店铺主题 + 父 SKU 勾选列表（不调西柚）。"""
    try:
        return toolbox.list_options(shop_id=(shop_id or "").strip())
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "readonly": True, "error": str(exc)}


@app.get("/api/toolbox/word-optimize")
def toolbox_word_optimize(shop_id: str = "", theme: str = "", enrich: int = 1,
                          limit: int = 80, budget: float = 600.0, refresh: int = 0):
    """入口 1：按店铺/主题一键优化词库（保留好词 / 删除废词 / 新增推荐 / 品牌词标红）。"""
    try:
        return toolbox.optimize_words(
            shop_id=(shop_id or "").strip(),
            theme=(theme or "").strip(),
            refresh_reports=bool(refresh),
            enable_xiyou=bool(enrich),
            limit=max(1, min(300, int(limit or 80))),
            run_budget=(budget if budget and budget > 0 else 600.0),
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "readonly": True, "error": str(exc)}


class ToolboxFbmBody(BaseModel):
    shop_id: str = ""
    parent_skus: List[str] = []
    margin: float = 0.35
    max_words: int = 5
    max_asins: int = 5
    enrich: int = 1
    refresh: int = 0
    budget: float = 1500.0


@app.post("/api/toolbox/fbm-words")
def toolbox_fbm_words(body: ToolboxFbmBody):
    """入口 2：勾选父 SKU + 默认估算毛利率 → 推荐 Exact 词与高价有流量非 Prime 竞品 ASIN。"""
    try:
        return toolbox.fbm_words(
            shop_id=(body.shop_id or "").strip(),
            parent_skus=body.parent_skus or [],
            margin=float(body.margin or 0.35),
            max_words=body.max_words,
            max_asins=body.max_asins,
            refresh_reports=bool(body.refresh),
            enable_xiyou=bool(body.enrich),
            run_budget=(body.budget if body.budget and body.budget > 0 else 1500.0),
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "readonly": True, "error": str(exc)}


class ToolboxCompetitorBody(BaseModel):
    query: str = ""
    shop_id: str = ""
    parent_sku: str = ""
    margin: float = 0.35
    enrich: int = 1
    budget: float = 500.0


@app.post("/api/toolbox/competitor")
def toolbox_competitor(body: ToolboxCompetitorBody):
    """入口 3：输入竞品 ASIN 或核心词 → 反查自然词/广告词/价格配送，只标未覆盖且 FBM 投得起的词。"""
    try:
        return toolbox.competitor_lookup(
            query=(body.query or "").strip(),
            shop_id=(body.shop_id or "").strip(),
            parent_sku=(body.parent_sku or "").strip(),
            margin=float(body.margin or 0.35),
            enable_xiyou=bool(body.enrich),
            run_budget=(body.budget if body.budget and body.budget > 0 else 500.0),
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "readonly": True, "error": str(exc)}


# ===========================================================================
# 运行日志与操作审计（v2.29）
# ===========================================================================
@app.get("/api/logs/erp-stats")
def logs_erp_stats(minutes: int = 60, limit: int = 100):
    """外部 ERP 请求速率 / 并发 / 登录态失效事件（诊断用）。"""
    try:
        return app_log.erp_stats(minutes=minutes, limit=limit)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


@app.get("/api/logs/audit")
def logs_audit(limit: int = 200, shop_id: str = "", action: str = "", result: str = "",
               keyword: str = "", start: str = "", end: str = ""):
    """操作审计记录（新的在前）。"""
    rows = app_log.list_audits(
        limit=limit, shop_id=shop_id.strip(), action=action.strip(),
        result=result.strip(), keyword=keyword.strip(),
        start=start.strip(), end=end.strip(),
    )
    return {"ok": True, "rows": rows, "count": len(rows)}


@app.get("/api/logs/files")
def logs_files():
    """列出数据目录下的运行日志文件。"""
    return {"ok": True, "files": app_log.list_log_files()}


@app.get("/api/logs/tail")
def logs_tail(file: str = "", lines: int = 300, level: str = "", keyword: str = ""):
    """查看某个日志文件末尾若干行（可按级别/关键词过滤）。"""
    return app_log.tail_log(file, lines=lines, level=level, keyword=keyword)


@app.get("/api/logs/download")
def logs_download(file: str = ""):
    """下载日志文件（文件名白名单校验，防目录穿越）。"""
    p = app_log.log_file_path(file)
    if not p:
        raise HTTPException(status_code=404, detail="日志文件不存在")
    return FileResponse(p, media_type="text/plain; charset=utf-8",
                        filename=os.path.basename(p))


# ===========================================================================
# 启动
# ===========================================================================
def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:
        pass


@app.on_event("startup")
def _on_startup():
    """应用启动时初始化数据库和调度器。"""
    app_log.setup_logging()
    app_log.ensure_schema()
    app_log.log("INFO", "app", f"服务启动 v{__version__} 数据目录={paths.HOME_DIR}")
    db.init_db()
    adcs.ensure_schema()
    shop_daily.ensure_table()
    scheduler.start_scheduler()
    # 登录态巡检：默认每 30 分钟并行探一次全部账号，失效立即标出来
    try:
        ka.start()
    except Exception as exc:  # noqa: BLE001 —— 巡检起不来不能挡住整个服务
        app_log.log_exception("app", "登录态巡检启动失败", exc)
        print(f"  [警告] 登录态巡检启动失败：{exc}")


@app.on_event("shutdown")
def _on_shutdown():
    """应用关闭时停止调度器与巡检。"""
    scheduler.stop_scheduler()
    ka.stop()
    app_log.log("INFO", "app", f"服务关闭 v{__version__}")


if __name__ == "__main__":
    import uvicorn

    host, port = "127.0.0.1", 8000
    url = f"http://{host}:{port}"
    threading.Timer(1.5, _open_browser, args=(url,)).start()
    print(f"\n  Amazon Bulk Ads Generator v{__version__} 已启动 -> {url}")
    print(f"  本地词库：{len(noun_matcher.dictionary)} 条  ({noun_matcher.dict_path})")
    print(f"  Cookie 状态：{'有效' if sf.has_valid_cookies() else '未配置'}")
    print(f"  定时任务：商品同步=每周一03:00, 搜索词同步=每日02:00 (Asia/Tokyo)\n")
    uvicorn.run("main:app", host=host, port=port, reload=False)
