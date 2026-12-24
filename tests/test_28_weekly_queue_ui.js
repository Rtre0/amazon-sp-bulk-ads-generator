/**
 * v2.32 前端验收：每周预筛队列（只读）页面 —— 防守队列 v3 + 进攻队列 A1/A2。
 *
 * 用真实 Vue 3 运行时在 jsdom 里跑 static/index.html，只打桩 fetch：
 *   1. 导航出现「每周预筛」，切页后请求 /api/weekly-queue（14 天 / 剔除 3 天 / 20 条 / 西柚补全）
 *   2. 防守端渲染：只读徽标、窗口说明、warnings、12 个汇总卡片、店铺熔断红框、
 *      失血/折叠/赢家/死活动/冷启动/待收割/1 单潜力池/父体兜底/重复活动/TACOS/毛利异常 表格
 *   3. 全程只发 GET 请求，没有任何写操作按钮
 *   4. 切店铺 / 改窗口后重新请求并带参数
 *   5. 切到进攻队列：请求 /api/attack-queue，渲染 A1 父体 / A1 待建词 / A2 打包 / A2 明细 / 漏斗
 *   6. 后端报错时页面显示错误信息
 *   7. 标签与漏斗辅助函数
 *
 * 运行：node tests/test_28_weekly_queue_ui.js
 */
const fs = require('fs');
const path = require('path');

const BASE = path.dirname(__dirname);
const HTML_PATH = path.join(BASE, 'static', 'index.html');
const VUE_PATH = path.join(BASE, 'tests', '_vendor', 'vue.global.prod.js');

let OK = 0, FAIL = 0;
const check = (name, cond, detail = '') => {
  if (cond) { OK++; console.log(`  [PASS] ${name} ${detail}`); }
  else { FAIL++; console.log(`  [FAIL] ${name} ${detail}`); }
};

let JSDOM;
try {
  ({ JSDOM } = require('jsdom'));
} catch (e) {
  console.error('需要 jsdom：在受管 node 工作区执行 npm install jsdom');
  process.exit(2);
}

const calls = [];
let failQueue = false;
let failAttack = false;

function json(obj, ok = true) {
  return { ok, status: ok ? 200 : 500, json: async () => obj };
}

const QUEUE = {
  ok: true,
  generated_at: '2026-12-24T10:00:00',
  readonly: true,
  window: {
    start: '2026-12-07', end: '2026-12-20', days: 14, attribution_days: 3,
    today: '2026-12-24', data_max_date: '2026-12-20',
    note: '窗口 2026-12-07 ~ 2026-12-20（14 天，剔除最近 3 天归因期）；本地搜索词数据最新到 2026-12-20，已按数据截止日截断',
  },
  thresholds: {
    days: 14, attribution_days: 3, tax_rate: 0.1, spend_ratio_line: 0.8, spend_cap_yen: 1500,
    protect_orders: 2, protect_acos_mult: 1.2, bad_single_mult: 2, bad_single_cap_yen: 3000,
    dead_spend_mult: 2, dead_spend_cap_yen: 3000, parent_bleed_mult: 0.3, parent_bleed_cap_yen: 2500,
    store_zero_order_cap_yen: 5000, store_high_acos: 1.0, store_high_acos_cap_yen: 15000,
    dead_no_exposure_days: 30, cold_start_min_days: 7, budget_util_line: 0.8,
    harvest_min_orders: 2, harvest_window_days: 30, tacos_window_days: 30,
    high_margin_line: 0.65, margin_fallback: 0.25, target_acos_default: 0.25, target_acos_override: null,
  },
  summary: {
    shops: 2, bleeding_terms: 2, folded_bleeding: 1, budget_winners: 1, dead_campaigns: 3,
    dead_no_exposure: 2, cold_start: 1, harvest_terms: 1, one_order_pool: 1,
    parent_bleeding: 1, duplicate_groups: 1, duplicate_campaigns: 2, store_alerts: 1,
    tacos_watch: 1, high_margin_parents: 1,
  },
  bleeding_terms: {
    total: 2,
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'lyl178',
        search_term: 'ベッセル タフフィットバケツ', search_term_zh: 'VESSEL 坚固水桶',
        brand_term: 'VESSEL', weekly_search_volume: 120, xiyou_matched: true,
        match_type: 'close_match', clicks: 30, ad_cost: 620.81, ad_orders: 0, ad_sales: 0,
        acos: null, unit_profit: 100, unit_profit_estimated: true, target_acos: 0.25,
        spend_ratio: 6.2081, kind: 'zero_order', action_level: 'negate_now',
        reason: '0 单且花费达到毛利的 6.21 倍（≥0.8 倍）', action: '立即精准否定（竞品品牌词：VESSEL）',
      },
      {
        shop_id: '100002', shop_name: '测试店二', parent_sku: 'hc063',
        search_term: 'ゴルフマット', search_term_zh: '高尔夫垫', brand_term: '',
        weekly_search_volume: 800, match_type: 'broad', clicks: 18, ad_cost: 70,
        ad_orders: 1, ad_sales: 70, acos: 1.0, unit_profit: 30, unit_profit_estimated: false,
        target_acos: 0.195, spend_ratio: 2.3333, kind: 'bad_single_order', action_level: 'reduce_bid',
        reason: '仅 1 单、ACOS 100% > 目标 20%×1.2，且花费 ≥ 2 倍毛利',
        action: '先降 bid 20%（周搜索量 800），7 天仍 0 单再否；明显不相关直接精准否定',
      },
    ],
  },
  folded_bleeding: {
    total: 1,
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'zln001', search_term: '使えない 商品',
        search_term_zh: '没用 商品', brand_term: '', weekly_search_volume: 0, ad_cost: 95,
        ad_orders: 0, campaign_name: '自动-zln001-老活动', action_level: 'folded',
        action: '先暂停所属活动（词随活动中止）；若保留活动则：立即精准否定（西柚近一周无搜索量）',
      },
    ],
  },
  budget_winners: {
    total: 1,
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'hua346',
        campaign_id: 'C3', campaign_name: '手动-精准-hua346-20261101',
        daily_budget: 100, spend: 1972.67, ad_sales: 31817, ad_orders: 96,
        acos: 0.062, target_acos: 0.381, utilization: 1.4083, tacos: 0.21,
        natural_share: 0.55, tacos_ok: true, action: '预算 +20~30%（确认 TACOS 达标与发货能力）',
      },
    ],
  },
  dead_campaigns: {
    total: 3, no_exposure_total: 2,
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'wx85',
        campaign_id: 'C4', campaign_name: '自动-wx85-20261001', daily_budget: 15,
        kind: 'loss_making', spend: 1181.01, ad_orders: 0, campaign_keyword: '',
        created_at: '2026-10-01', age_days: 84, search_term_zh: '', weekly_search_volume: null,
        period_start: '2026-12-07', period_end: '2026-12-20', period_days: 14,
        reason: '14 天 0 单且花费 23.62 倍毛利（≥2 倍）', tacos: 0.32,
        target_acos: 0.25, tacos_protect: false, action_level: 'pause',
        action: '暂停（14 天 0 单且花费达到止损阈值）',
      },
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'lyl178',
        campaign_id: 'C5', campaign_name: '手动-精准-lyl178-20260801', daily_budget: 5,
        kind: 'no_exposure', spend: 0, ad_orders: 0, campaign_keyword: '電気バケツ',
        created_at: '2026-08-01', age_days: 145, search_term_zh: '电热水桶', weekly_search_volume: 800,
        period_start: '2026-11-25', period_end: '2026-12-24', period_days: 30,
        reason: '创建 145 天、30 天 0 曝光', tacos: null, target_acos: 0.25,
        tacos_protect: false, action_level: 'raise_bid',
        action: '西柚有搜索量 800/周：建议 bid +15% 观察 7 天',
      },
    ],
  },
  cold_start: {
    total: 1,
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'lyl57',
        campaign_id: 'C7', campaign_name: '自动-lyl57-20261210', daily_budget: 100,
        kind: 'cold_start', spend: 0, ad_orders: 0, campaign_keyword: '',
        created_at: '2026-12-10', age_days: 14, search_term_zh: '', weekly_search_volume: null,
        reason: '创建 14 天、近 30 天 0 曝光（未满 30 天，属冷启动）',
        action_level: 'manual_check', action: '非手动关键词活动（自动/ASIN 投放）：到广告后台核对投放/竞价后再决定',
      },
    ],
  },
  harvest_terms: {
    total: 1,
    rows: [
      {
        shop_id: '100002', shop_name: '测试店二', parent_sku: 'hc063',
        search_term: 'ゴルフマット', search_term_zh: '高尔夫垫', weekly_search_volume: 600,
        match_type: 'close_match', clicks: 31, ad_cost: 61.2, ad_orders: 3,
        ad_sales: 420, acos: 0.1457, target_acos: 0.25, unit_profit: 80, grade: 'A',
        action: '新建 Exact 手动活动承接（独立预算）；原活动该词稳定前先不否',
      },
    ],
  },
  one_order_pool: {
    total: 1,
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'lyl139',
        search_term: '縁起物 置物', search_term_zh: '吉祥物摆件', brand_term: '',
        weekly_search_volume: 94, monthly_search_volume: 404, suggested_bid: 50,
        fbm_cpc_text: '¥25.0~¥30.0', fbm_win_rate_ref: 0.32, non_prime_share: 0.4,
        low_rating_share: 0.2, action_level: 'build_exact',
        top_asins: [{ asin: 'B0D8ZHXJ78', price: 1400, stars: null, ratings: 0, fulfillment: 'FBM' }],
        action: '可建 Exact（FBM 胜率参考 32%，周搜索量 94）',
      },
    ],
  },
  parent_bleeding: {
    total: 1,
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'zln215', spend: 3932.78,
        ad_sales: 0, ad_orders: 0, campaigns_count: 29, threshold: 2162.14,
        top_campaigns: [{ campaign_id: 'C8', campaign_name: 'zln215-不锈钢网-复制6', spend: 627.17 }],
        reason: '父体 14 天 0 单且活动报表花费 ¥3,933 ≥ 阈值 ¥2,162', action: '暂停该父体全部在投活动，先停损',
      },
    ],
  },
  duplicate_campaigns: {
    total: 2, groups: 1,
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'hyy014',
        group_name: 'hyy014-铁丝网-自动投放-复制 8', group_size: 13, created_at: '2026-12-01',
        campaign_id: 'C9', campaign_name: 'hyy014-铁丝网-20260826-自动投放_4 复制 8',
        daily_budget: 100, spend: 0, ad_sales: 0, ad_orders: 0, keep: true,
        action: '保留（主力：出单/销售最优）',
      },
    ],
  },
  store_alerts: {
    total: 1,
    rows: [
      {
        shop_id: '100002', shop_name: '测试店二', reasons: ['近 30 天 0 单且花费 ¥6,000 ≥ ¥5,000'],
        ad_cost_30d: 6000, ad_orders_30d: 0, sales_ex_30d: 12000,
        top_parents: [{ parent_sku: 'ff019', ad_cost: 3688, ad_orders: 0, campaigns_count: 12, acos: null }],
        action: '先停全部在投活动，逐父体复盘后再重开',
      },
    ],
  },
  tacos_watch: {
    total: 1,
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'y022',
        acos: 0.55, tacos: 0.257, target_acos: 0.407, natural_share: 0.53,
        ad_cost: 410, sales_ex: 1600, sales: 1760, period_start: '2026-11-21',
        period_end: '2026-12-20', kind: 'protect',
        action: '广告 ACOS 超标但 TACOS 达标、自然单占比高：不关，降 bid / 限预算优化',
      },
    ],
  },
  audit: {
    tax_rate: 0.1, high_margin_line: 0.65, high_margin_total: 1,
    note: '赛狐利润未扣采购成本/FBM 泡重运费，毛利率 >65% 的父体需人工复核',
    high_margin_parents: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'hyy060', profit_rate: 0.9777,
        sales: 11179, sales_ex: 10162.73, profit_ex: 9936.56, qty: 1,
        unit_profit: 9936.56, ad_cost: 136.17,
      },
    ],
  },
  xiyou: {
    enabled: true, calls: 2, cache_hits: 4, credits_spent: 3.0, credits_cached: 11.0,
    errors: [], usage_after: { week_used: 200, week_limit: 10000, month_used: 200, month_limit: 30000 },
    note: '西柚 MCP 由后端按需调用并落库缓存（翻译永久、词指标/ASIN 信息 14 天）；只补全候选清单，前端不直调。',
  },
  warnings: ['部分父体没有毛利缓存（4569 条搜索词按 售价×25% 估算毛利）'],
};

const ATTACK = {
  ok: true, readonly: true, generated_at: '2026-12-24T11:30:00', country: 'JP',
  window: {
    start: '2026-12-07', end: '2026-12-20', days: 14, attribution_days: 3,
    today: '2026-12-24', data_max_date: '2026-12-20',
    note: '窗口 2026-12-07 ~ 2026-12-20（14 天，剔除最近 3 天归因期）',
  },
  thresholds: {
    min_main_orders: 5, min_real_margin: 0.25, max_exact_campaigns: 3, top_parents_per_shop: 30,
    min_weekly_volume: 100, min_fbm_win_rate: 0.3, assumed_cvr: 0.08, exact_start_budget: 300,
    asin_start_budget: 300, asin_price_premium: 1.15, fba_max_stars: 3.9, fba_max_ratings: 30,
    max_words_per_parent: 5, max_asins_per_bundle: 5, min_asins_per_bundle: 3,
  },
  a1: {
    total: 1, parents_total: 1,
    parents: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'zln015', theme: '防兽网',
        our_price: 25825.57, orders_total: 29, orders_basis: '产品总览窗口销量', orders_30d: 1,
        qty_30d: 1, profit_rate: 0.6349, unit_profit: 13042.7, target_acos: 0.4127,
        tacos_30d: 0.1541, acos_30d: 0.8604, natural_share_30d: 0.8208, exact_campaigns: 1,
        local_candidates: { total: 4 }, keywords: [{ keyword: 'ドッグラン フェンス 屋外' }],
      },
    ],
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'zln015',
        keyword: 'ドッグラン フェンス 屋外', search_term_zh: '狗狗跑步场 户外围栏',
        source: '13店复用', weekly_search_volume: 343, monthly_search_volume: 1475,
        aba_rank: 123011, competitive_difficulty: 66, suggested_bid: 55.35,
        fbm_cpc_low: 27.68, fbm_cpc_high: 33.21, fbm_cpc_text: '¥27.7~¥33.2',
        affordable_cpc: 38, affordable_source: '13店同主题真实 avg CPC',
        fbm_win_rate_ref: 0.32, non_prime_share: 0.4, low_rating_share: 0.2,
        top_asins: [{ asin: 'B07H5D8M2Q', price: 11980, stars: 4.0, ratings: 421, fulfillment: 'FBM' }],
        local_orders: 1, local_shops: 1, start_budget: 300,
        dedupe_status: '无同词 Exact（enabled / paused 均已查）',
        score: 42.34, action: '建 Exact 精准活动（单活动 1 词，起步预算 ≥ 300 日元/天）',
      },
    ],
    funnel: {
      a1_parents_total: 328, a1_parents_orders_ge5: 62, a1_reject_margin_suspect: 33,
      a1_parents_selected: 6, a1_keywords_raw: 69, a1_reject_cpc_over: 24, a1_selected: 1,
    },
  },
  a2: {
    total: 1, parents_total: 1, bundles_total: 0, bundles: [],
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'zln105', our_price: 22816.59,
        target_asin: 'B0CJ4B7PRM', target_title: 'KAGUCOCO キッチンカウンター', brand: 'KAGUCOCO',
        fulfillment: 'FBM', is_fbm: true, price: 42999, price_diff: 0.8845, stars: 4.6,
        ratings: 50, orders_30d: 0, traffic_7d: 7869, suggested_bid: 80,
        dedupe_status: '未投放（近 90 天该父体无该 ASIN 曝光/花费）', bundle_ready: false,
        action: '合格 ASIN 仅 1 个（<3），暂不打包',
      },
    ],
    parents: [],
    funnel: {
      a2_candidates: 172, a2_reject_dup: 43, a2_reject_price_low_local: 123,
      a2_reject_prime_strong: 4, a2_selected_asins: 1, a2_reject_insufficient_bundle: 11, a2_bundles: 0,
    },
  },
  xiyou: {
    enabled: true, calls: 0, cache_hits: 39, credits_spent: 0, credits_cached: 102,
    usage_after: { week_used: 200, week_limit: 10000, month_used: 200, month_limit: 30000 },
    note: '西柚 MCP 由后端按需调用并落库缓存；进攻队列只读预览。',
  },
  warnings: [],
};

const SHOPS = [
  { shop_id: '100001', shop_name: '测试店一' },
  { shop_id: '100002', shop_name: '测试店二' },
];

function makeFetch() {
  return async (url, opts) => {
    const u = String(url);
    const method = ((opts && opts.method) || 'GET').toUpperCase();
    calls.push({ url: u, method });
    if (u.startsWith('/api/weekly-queue')) {
      if (failQueue) return json({ ok: false, error: '预筛读取失败' }, false);
      return json(QUEUE);
    }
    if (u.startsWith('/api/attack-queue')) {
      if (failAttack) return json({ ok: false, error: '进攻队列读取失败' }, false);
      return json(ATTACK);
    }
    if (u === '/api/shops') return json({ shops: SHOPS });
    if (u.includes('/portfolios')) return json({ ok: true, portfolios: [] });
    return json({ detail: 'unhandled ' + u }, false);
  };
}

const html = fs.readFileSync(HTML_PATH, 'utf8');
const vueSrc = fs.readFileSync(VUE_PATH, 'utf8').replace(/<\/script/gi, '<\\/script');
const HOOK = `<script>(function(){
  var orig = Vue.createApp;
  Vue.createApp = function(){
    var app = orig.apply(this, arguments);
    var om = app.mount;
    app.mount = function(sel){ var vm = om.call(this, sel); window.__vm = vm; return vm; };
    return app;
  };
})();</script>`;
const patched = html
  .replace(/<script src="https:\/\/cdn\.tailwindcss\.com"><\/script>/, '')
  .replace(/<script src="https:\/\/unpkg\.com\/vue@3\/dist\/vue\.global\.prod\.js"><\/script>/,
           () => `<script>${vueSrc}</script>${HOOK}`);
if (patched.includes('unpkg.com/vue@3')) {
  console.log('  [FAIL] Vue CDN 标签未被替换，测试环境构造失败');
  process.exit(1);
}

const dom = new JSDOM(patched, {
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  url: 'http://127.0.0.1:8000/',
  beforeParse(win) {
    win.__noAutoAdSync = true;
    win.fetch = makeFetch();
    win.confirm = () => true;
    win.URL.createObjectURL = () => 'blob:test';
    win.URL.revokeObjectURL = () => {};
  },
});
const { window } = dom;
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

(async () => {
  console.log('='.repeat(78));
  console.log('v2.32 前端验收：每周预筛队列（只读）· 防守 v3 + 进攻 A1/A2');
  console.log('='.repeat(78));
  const vm = window.__vm;
  if (!vm) { console.log('  [FAIL] 未能获取 Vue 组件实例'); process.exit(1); }
  await sleep(150);
  const doc = window.document;

  console.log('\n[1] 入口与默认请求');
  const navBtns = [...doc.querySelectorAll('nav button')].map(b => b.textContent.trim());
  check('导航里有「每周预筛」', navBtns.some(t => t.includes('每周预筛')), JSON.stringify(navBtns));
  check('默认不在该页', vm.activeTab === 'auto', vm.activeTab);
  calls.length = 0;
  await vm.switchTab('queue');
  await sleep(150);
  check('切到每周预筛页', vm.activeTab === 'queue');
  const qcall = calls.find(c => c.url.startsWith('/api/weekly-queue'));
  check('进页请求 /api/weekly-queue', !!qcall, JSON.stringify(calls.map(c => c.url)));
  check('默认参数 14 天 / 剔除 3 天 / 20 条 / 西柚补全',
        !!qcall && qcall.url.includes('days=14') && qcall.url.includes('attribution_days=3')
        && qcall.url.includes('limit=20') && qcall.url.includes('enrich=1') && !qcall.url.includes('shop_id='),
        qcall ? qcall.url : '');
  check('全部店铺默认不传 shop_id', vm.wqShopId === '');
  check('默认在防守队列', vm.wqMode === 'defense');

  console.log('\n[2] 防守端渲染');
  const page = doc.querySelector('#queue-page');
  check('页面渲染出来', !!page);
  const pageText = page.textContent;
  check('有只读提示', pageText.includes('只读预览') && pageText.includes('不会修改任何广告'));
  check('窗口说明已显示', pageText.includes('2026-12-07 ~ 2026-12-20') && pageText.includes('已按数据截止日截断'));
  check('warnings 已显示', pageText.includes('4569 条搜索词按 售价×25% 估算毛利'));
  check('店铺级熔断红框显示', !!doc.querySelector('#wq-alerts')
        && doc.querySelector('#wq-alerts').textContent.includes('近 30 天 0 单且花费 ¥6,000')
        && doc.querySelector('#wq-alerts').textContent.includes('ff019'));
  const cards = [...doc.querySelectorAll('#wq-summary > div')].map(d => d.textContent.replace(/\s+/g, ' ').trim());
  check('汇总卡片 12 个', cards.length === 12, String(cards.length));
  check('汇总数字正确', cards.some(t => t.includes('失血搜索词') && t.includes('2'))
        && cards.some(t => t.includes('折叠失血词') && t.includes('1'))
        && cards.some(t => t.includes('预算受限赢家') && t.includes('1'))
        && cards.some(t => t.includes('死活动') && t.includes('3') && t.includes('0 曝光 2'))
        && cards.some(t => t.includes('冷启动 0 曝光') && t.includes('1'))
        && cards.some(t => t.includes('待收割新词') && t.includes('1'))
        && cards.some(t => t.includes('1 单潜力池') && t.includes('1'))
        && cards.some(t => t.includes('父体级失血') && t.includes('1'))
        && cards.some(t => t.includes('重复活动') && t.includes('2') && t.includes('1 组'))
        && cards.some(t => t.includes('店铺熔断') && t.includes('1'))
        && cards.some(t => t.includes('TACOS 观察') && t.includes('1'))
        && cards.some(t => t.includes('毛利异常父体') && t.includes('1')),
        JSON.stringify(cards));

  console.log('\n[3] 防守端各清单表格');
  const rowsOf = (sel) => [...doc.querySelectorAll(sel + ' tbody tr')];
  check('失血词 2 行', rowsOf('#wq-bleeding').length === 2, String(rowsOf('#wq-bleeding').length));
  const bleedText = doc.querySelector('#wq-bleeding').textContent;
  check('失血词显示词中文', bleedText.includes('VESSEL 坚固水桶'));
  check('失血词竞品品牌词标红标签', bleedText.includes('竞品品牌词 VESSEL'));
  check('失血词显示周搜索量', bleedText.includes('800'));
  check('失血词判定标签：立即精准否定', bleedText.includes('立即精准否定'));
  check('失血词判定标签：先降 bid', bleedText.includes('先降 bid'));
  check('失血词行显示估算标记 *', bleedText.includes('*'));
  check('折叠失血 1 行', rowsOf('#wq-folded').length === 1);
  check('折叠失血显示随活动中止', doc.querySelector('#wq-folded').textContent.includes('随活动中止'));
  check('赢家 1 行', rowsOf('#wq-winners').length === 1);
  check('赢家显示 ACOS 6.2%', doc.querySelector('#wq-winners').textContent.includes('6.2%'));
  check('死活动 2 行', rowsOf('#wq-dead').length === 2, String(rowsOf('#wq-dead').length));
  const deadText = doc.querySelector('#wq-dead').textContent;
  check('死活动展示总数与 0 曝光数', deadText.includes('共 3 条（其中 0 曝光 2 条）'));
  check('死活动显示创建日期与天数', deadText.includes('2026-08-01') && deadText.includes('145 天'));
  check('死活动显示手动词与西柚建议', deadText.includes('電気バケツ') && deadText.includes('加 bid 15%'));
  check('冷启动 1 行', rowsOf('#wq-cold').length === 1);
  check('冷启动显示人工核对', doc.querySelector('#wq-cold').textContent.includes('人工核对'));
  check('待收割 1 行', rowsOf('#wq-harvest').length === 1);
  check('1 单潜力池 1 行', rowsOf('#wq-pool').length === 1);
  const poolText = doc.querySelector('#wq-pool').textContent;
  check('潜力池显示 FBM 折算 CPC 与胜率', poolText.includes('¥25.0~¥30.0') && poolText.includes('32.0%'));
  check('父体兜底 1 行', rowsOf('#wq-parent').length === 1);
  check('重复活动 1 行', rowsOf('#wq-dup').length === 1);
  check('TACOS 观察 1 行', rowsOf('#wq-tacos').length === 1);
  check('TACOS 观察显示保护标签', doc.querySelector('#wq-tacos').textContent.includes('保护（别误杀）'));
  check('TACOS 观察显示 TACOS 25.7%', doc.querySelector('#wq-tacos').textContent.includes('25.7%'));
  check('TACOS 观察显示税抜销售额', doc.querySelector('#wq-tacos').textContent.includes('税抜销售额'));
  check('高毛利异常 1 行', rowsOf('#wq-audit').length === 1);
  check('高毛利异常显示 97.8%', doc.querySelector('#wq-audit').textContent.includes('97.8%'));
  check('西柚用量条显示', doc.querySelector('#wq-xiyou').textContent.includes('新增消耗 3 credits'));

  console.log('\n[4] 只读约束');
  const writeCalls = calls.filter(c => c.method !== 'GET');
  check('全程没有任何写请求（POST/PUT/DELETE）', writeCalls.length === 0,
        JSON.stringify(writeCalls.map(c => c.method + ' ' + c.url)));
  const pageBtns = [...page.querySelectorAll('button')].map(b => b.textContent.trim());
  check('页面里没有写操作按钮', !pageBtns.some(t => /创建|暂停|否词|推送|加预算|删除/.test(t)),
        JSON.stringify(pageBtns));

  console.log('\n[5] 切店铺 / 改窗口后重新筛选');
  calls.length = 0;
  vm.wqShopId = '100002';
  vm.wqDays = 7;
  vm.wqAttrDays = 1;
  vm.wqLimit = 50;
  vm.wqRefresh = true;
  await vm.wqLoad();
  await sleep(80);
  const q2 = calls.find(c => c.url.startsWith('/api/weekly-queue'));
  check('带上 shop_id / days / attribution_days / limit / refresh',
        !!q2 && q2.url.includes('shop_id=100002') && q2.url.includes('days=7')
        && q2.url.includes('attribution_days=1') && q2.url.includes('limit=50') && q2.url.includes('refresh=1'),
        q2 ? q2.url : '');
  vm.wqRefresh = false;
  vm.wqEnrich = false;
  calls.length = 0;
  await vm.wqLoad();
  await sleep(60);
  const q3 = calls.find(c => c.url.startsWith('/api/weekly-queue'));
  check('关掉西柚补全时 enrich=0', !!q3 && q3.url.includes('enrich=0'), q3 ? q3.url : '');
  vm.wqEnrich = true;

  console.log('\n[6] 进攻队列（A1/A2）');
  calls.length = 0;
  await vm.wqSwitchMode('attack');
  await sleep(120);
  const acall = calls.find(c => c.url.startsWith('/api/attack-queue'));
  check('切到进攻队列请求 /api/attack-queue', !!acall, JSON.stringify(calls.map(c => c.url)));
  check('进攻请求带 enrich=1 与 budget=2500',
        !!acall && acall.url.includes('enrich=1') && acall.url.includes('budget=2500') && acall.url.includes('shop_id=100002'),
        acall ? acall.url : '');
  const aqText = doc.querySelector('#wq-attack').textContent;
  check('A1 待建词表渲染 1 行', rowsOf('#aq-a1').length === 1);
  check('A1 显示推荐词与词中文', aqText.includes('ドッグラン フェンス 屋外') && aqText.includes('狗狗跑步场 户外围栏'));
  check('A1 说明词中文只翻推荐词', aqText.includes('只翻译推荐词本身'));
  check('A1 显示来源/周搜索量/FBM CPC/胜率',
        aqText.includes('13店复用') && aqText.includes('343') && aqText.includes('¥27.7~¥33.2') && aqText.includes('32.0%'));
  check('A1 入选父体表 1 行', rowsOf('#aq-parents').length === 1);
  check('A1 漏斗显示卡点', doc.querySelector('#aq-funnel').textContent.includes('剔除：FBM 折算 CPC 超红线')
        && doc.querySelector('#aq-funnel').textContent.includes('24'));
  check('A2 明细 1 行', rowsOf('#aq-a2-rows').length === 1);
  check('A2 显示目标 ASIN 与配送方式', aqText.includes('B0CJ4B7PRM') && aqText.includes('FBM'));
  check('A2 空打包提示', aqText.includes('暂无可打包活动'));
  check('A2 漏斗显示未成团', doc.querySelector('#aq-a2-funnel').textContent.includes('未成团：父体合格 ASIN <3'));
  check('进攻西柚用量条显示', doc.querySelector('#aq-xiyou').textContent.includes('缓存命中 39 次'));
  check('切模式后仍无写请求', calls.every(c => c.method === 'GET'));

  failAttack = true;
  await vm.wqLoadAttack();
  await sleep(60);
  check('进攻接口报错提示', vm.wqAttackError.includes('进攻队列读取失败'), vm.wqAttackError);
  check('进攻出错时旧数据清空', Object.keys(vm.wqAttackData).length === 0);
  failAttack = false;

  await vm.wqSwitchMode('defense');
  await sleep(60);

  console.log('\n[7] 防守端后端报错提示');
  failQueue = true;
  await vm.wqLoad();
  await sleep(60);
  check('错误信息显示在页面', vm.wqError.includes('预筛读取失败'), vm.wqError);
  check('出错时旧数据清空', Object.keys(vm.wqData).length === 0);
  check('页面渲染错误文字', doc.querySelector('#queue-page').textContent.includes('预筛读取失败'));
  failQueue = false;

  console.log('\n[8] 格式化与标签辅助函数');
  check('wqPct 百分比', vm.wqPct(0.1234) === '12.3%', vm.wqPct(0.1234));
  check('wqPct 空值显示 —', vm.wqPct(null) === '—' && vm.wqPct(undefined) === '—');
  check('wqMoney 两位小数', vm.wqMoney(12.5) === '12.50' && vm.wqMoney(null) === '—');
  check('wqTacosLabel 三种判定', vm.wqTacosLabel('protect').includes('保护')
        && vm.wqTacosLabel('harvest_only').includes('不加预算')
        && vm.wqTacosLabel('tacos_bad').includes('超标'));
  check('wqKindLabel 五种类型', vm.wqKindLabel('zero_order') === '0 单超线'
        && vm.wqKindLabel('bad_single_order') === '1 单爆表'
        && vm.wqKindLabel('no_exposure') === '0 曝光'
        && vm.wqKindLabel('loss_making') === '0 单亏损'
        && vm.wqKindLabel('cold_start') === '冷启动 0 曝光');
  check('wqLevelLabel 判定文案', vm.wqLevelLabel('negate_now') === '立即精准否定'
        && vm.wqLevelLabel('raise_bid') === '加 bid 15%'
        && vm.wqLevelLabel('build_exact') === '建 Exact'
        && vm.wqLevelLabel('manual_check') === '人工核对');
  check('wqLevelClass 颜色映射', vm.wqLevelClass('negate_now').includes('rose')
        && vm.wqLevelClass('reduce_bid').includes('amber')
        && vm.wqLevelClass('build_exact').includes('emerald')
        && vm.wqLevelClass('test_only').includes('blue'));
  const f1 = vm.wqFunnelRows({ a1_parents_total: 328, a1_reject_margin_suspect: 33, a1_selected: 1 });
  check('wqFunnelRows A1 顺序与剔除标记', f1.length === 3 && f1[0].label === '本店父体总数'
        && f1[1].label.includes('毛利异常') && f1[1].reject === true && f1[2].reject === false);
  const f2 = vm.wqFunnelRows({ a2_candidates: 172, a2_reject_price_low_local: 123, a2_bundles: 0 }, true);
  check('wqFunnelRows A2 标签', f2.length === 3 && f2[1].label.includes('本地售价')
        && f2[1].value === 123 && f2[2].label === '可打包活动');

  console.log('\n' + '='.repeat(78));
  console.log(`结果：PASS ${OK}  FAIL ${FAIL}`);
  console.log('='.repeat(78));
  process.exit(FAIL ? 1 : 0);
})().catch(e => { console.log('  [FAIL] 异常：' + (e && e.stack || e)); process.exit(1); });
