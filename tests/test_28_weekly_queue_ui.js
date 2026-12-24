/**
 * v2.31 前端验收：每周预筛队列（只读）页面。
 *
 * 用真实 Vue 3 运行时在 jsdom 里跑 static/index.html，只打桩 fetch：
 *   1. 导航出现「每周预筛」，切页后请求 /api/weekly-queue（默认 14 天 / 剔除 3 天 / 20 条）
 *   2. 页面渲染：只读徽标、窗口说明、warnings、6 个汇总卡片、5 类清单表格
 *   3. 全程只发 GET 请求，没有任何写操作
 *   4. 切店铺 / 改窗口后重新请求并带参数
 *   5. 后端报错时页面显示错误信息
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
    days: 14, attribution_days: 3, spend_ratio_line: 0.8, protect_orders: 2,
    protect_acos_mult: 1.2, bad_single_mult: 2, dead_spend_mult: 2,
    dead_no_exposure_days: 30, budget_util_line: 0.8, margin_fallback: 0.25,
    target_acos_default: 0.25, target_acos_override: null,
  },
  summary: {
    shops: 13, bleeding_terms: 4, budget_winners: 2, dead_campaigns: 3,
    dead_no_exposure: 2, harvest_terms: 5, tacos_watch: 6,
  },
  bleeding_terms: {
    total: 4,
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'rs053',
        search_term: '吊り下げラック', campaign_id: 'C1', campaign_name: '手动-rs053',
        match_type: 'close_match', impressions: 300, clicks: 42, ad_cost: 620.81,
        ad_orders: 0, ad_sales: 0, acos: null, unit_profit: 100, unit_profit_estimated: true,
        target_acos: 0.25, spend_ratio: 6.2081, kind: 'zero_order',
        reason: '0 单且花费达到毛利的 6.21 倍（≥0.8 倍）',
        action: '先降 bid 20%，7 天仍 0 单再否；明显不相关直接精准否定',
      },
      {
        shop_id: '100002', shop_name: '测试店二', parent_sku: 'hc063',
        search_term: 'ゴルフマット', campaign_id: 'C2', campaign_name: '自动-hc063',
        match_type: 'broad', impressions: 200, clicks: 18, ad_cost: 70,
        ad_orders: 1, ad_sales: 70, acos: 1.0, unit_profit: 30, unit_profit_estimated: false,
        target_acos: 0.195, spend_ratio: 2.3333, kind: 'bad_single_order',
        reason: '仅 1 单、ACOS 100% > 目标 20%×1.2，且花费 ≥ 2 倍毛利',
        action: '不保护：按亏损词先降价/再否（先看是否已出 2 单或 ACOS 达标）',
      },
    ],
  },
  budget_winners: {
    total: 2,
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
        kind: 'loss_making', spend: 1181.01, ad_orders: 0,
        period_start: '2026-12-07', period_end: '2026-12-20', period_days: 14,
        reason: '14 天 0 单且花费 23.62 倍毛利（≥2 倍）', tacos: 0.32,
        target_acos: 0.25, tacos_protect: false, action: '暂停（14 天 0 单且花费 ≥ 2 倍毛利）',
      },
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'lyl178',
        campaign_id: 'C5', campaign_name: '自动-lyl178-20260801', daily_budget: 5,
        kind: 'no_exposure', spend: 0, ad_orders: 0,
        period_start: '2026-11-25', period_end: '2026-12-24', period_days: 30,
        reason: '30 天 0 曝光', tacos: null, target_acos: 0.25,
        tacos_protect: false, action: '30 天 0 曝光：暂停 / 归档',
      },
    ],
  },
  harvest_terms: {
    total: 5,
    rows: [
      {
        shop_id: '100002', shop_name: '测试店二', parent_sku: 'hc063',
        search_term: 'ゴルフマット', campaign_id: 'C6', campaign_name: '自动-hc063-20261101',
        match_type: 'close_match', clicks: 31, ad_cost: 61.2, ad_orders: 3,
        ad_sales: 420, acos: 0.1457, target_acos: 0.25, unit_profit: 80,
        action: '新建 Exact 手动活动承接（独立预算）；原活动该词稳定前先不否',
      },
    ],
  },
  tacos_watch: {
    total: 6,
    rows: [
      {
        shop_id: '100001', shop_name: '测试店一', parent_sku: 'y022',
        acos: 0.55, tacos: 0.257, target_acos: 0.407, natural_share: 0.53,
        ad_cost: 410, sales: 1600, profit_rate: 0.626, period_start: '2026-12-01',
        period_end: '2026-12-14', kind: 'protect',
        action: '广告 ACOS 超标但 TACOS 达标、自然单占比高：不关，降 bid / 限预算优化',
      },
    ],
  },
  sources: {
    search_terms_max_date: '2026-12-20', board_cache_shops: 13, board_meta: {},
    campaign_details_shops: 13, campaign_details_meta: {},
  },
  warnings: ['部分父体没有毛利缓存（4569 条搜索词按 售价×25% 估算毛利）'],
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
  console.log('v2.31 前端验收：每周预筛队列（只读）');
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
  await sleep(120);
  check('切到每周预筛页', vm.activeTab === 'queue');
  const qcall = calls.find(c => c.url.startsWith('/api/weekly-queue'));
  check('进页请求 /api/weekly-queue', !!qcall, JSON.stringify(calls.map(c => c.url)));
  check('默认参数 14 天 / 剔除 3 天 / 20 条',
        !!qcall && qcall.url.includes('days=14') && qcall.url.includes('attribution_days=3')
        && qcall.url.includes('limit=20') && !qcall.url.includes('shop_id='),
        qcall ? qcall.url : '');
  check('全部店铺默认不传 shop_id', vm.wqShopId === '');

  console.log('\n[2] 页面渲染');
  const page = doc.querySelector('#queue-page');
  check('页面渲染出来', !!page);
  const pageText = page.textContent;
  check('有只读提示', pageText.includes('只读预览') && pageText.includes('不会修改任何广告'));
  check('窗口说明已显示', pageText.includes('2026-12-07 ~ 2026-12-20') && pageText.includes('已按数据截止日截断'));
  check('warnings 已显示', pageText.includes('4569 条搜索词按 售价×25% 估算毛利'));
  const cards = [...doc.querySelectorAll('#wq-summary > div')].map(d => d.textContent.replace(/\s+/g, ' ').trim());
  check('汇总卡片 6 个', cards.length === 6, String(cards.length));
  check('汇总数字正确', cards.some(t => t.includes('失血搜索词') && t.includes('4'))
        && cards.some(t => t.includes('预算受限赢家') && t.includes('2'))
        && cards.some(t => t.includes('死活动') && t.includes('3') && t.includes('0 曝光 2'))
        && cards.some(t => t.includes('待收割新词') && t.includes('5'))
        && cards.some(t => t.includes('TACOS 观察') && t.includes('6')),
        JSON.stringify(cards));

  console.log('\n[3] 5 类清单表格');
  const rowsOf = (sel) => [...doc.querySelectorAll(sel + ' tbody tr')];
  check('失血词 2 行', rowsOf('#wq-bleeding').length === 2, String(rowsOf('#wq-bleeding').length));
  check('失血词表头含 花费/毛利', doc.querySelector('#wq-bleeding').textContent.includes('花费/毛利'));
  check('失血词行显示估算标记 *', doc.querySelector('#wq-bleeding').textContent.includes('*'));
  check('失血词判定标签显示', doc.querySelector('#wq-bleeding').textContent.includes('0 单超线'));
  check('赢家 1 行', rowsOf('#wq-winners').length === 1);
  check('赢家显示 ACOS 6.2%', doc.querySelector('#wq-winners').textContent.includes('6.2%'));
  check('死活动 2 行', rowsOf('#wq-dead').length === 2, String(rowsOf('#wq-dead').length));
  check('死活动展示总数与 0 曝光数', doc.querySelector('#wq-dead').textContent.includes('共 3 条（其中 0 曝光 2 条）'));
  check('死活动 0 曝光原因显示', doc.querySelector('#wq-dead').textContent.includes('30 天 0 曝光'));
  check('待收割 1 行', rowsOf('#wq-harvest').length === 1);
  check('TACOS 观察 1 行', rowsOf('#wq-tacos').length === 1);
  check('TACOS 观察显示保护标签', doc.querySelector('#wq-tacos').textContent.includes('保护（别误杀）'));
  check('TACOS 观察显示 TACOS 25.7%', doc.querySelector('#wq-tacos').textContent.includes('25.7%'));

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
  await vm.wqLoad();
  await sleep(60);
  const q2 = calls.find(c => c.url.startsWith('/api/weekly-queue'));
  check('带上 shop_id / days / attribution_days / limit',
        !!q2 && q2.url.includes('shop_id=100002') && q2.url.includes('days=7')
        && q2.url.includes('attribution_days=1') && q2.url.includes('limit=50'),
        q2 ? q2.url : '');

  console.log('\n[6] 后端报错提示');
  failQueue = true;
  await vm.wqLoad();
  await sleep(60);
  check('错误信息显示在页面', vm.wqError.includes('预筛读取失败'), vm.wqError);
  check('出错时旧数据清空', Object.keys(vm.wqData).length === 0);
  check('页面渲染错误文字', doc.querySelector('#queue-page').textContent.includes('预筛读取失败'));
  failQueue = false;

  console.log('\n[7] 格式化辅助函数');
  check('wqPct 百分比', vm.wqPct(0.1234) === '12.3%', vm.wqPct(0.1234));
  check('wqPct 空值显示 —', vm.wqPct(null) === '—' && vm.wqPct(undefined) === '—');
  check('wqMoney 两位小数', vm.wqMoney(12.5) === '12.50' && vm.wqMoney(null) === '—');
  check('wqTacosLabel 三种判定', vm.wqTacosLabel('protect').includes('保护')
        && vm.wqTacosLabel('harvest_only').includes('不加预算')
        && vm.wqTacosLabel('tacos_bad').includes('超标'));
  check('wqKindLabel 四种类型', vm.wqKindLabel('zero_order') === '0 单超线'
        && vm.wqKindLabel('bad_single_order') === '1 单爆表'
        && vm.wqKindLabel('no_exposure') === '0 曝光'
        && vm.wqKindLabel('loss_making') === '0 单亏损');

  console.log('\n' + '='.repeat(78));
  console.log(`结果：PASS ${OK}  FAIL ${FAIL}`);
  console.log('='.repeat(78));
  process.exit(FAIL ? 1 : 0);
})().catch(e => { console.log('  [FAIL] 异常：' + (e && e.stack || e)); process.exit(1); });
