/**
 * v2.30 前端验收：产品总览「开自动广告」设置弹窗 + 历史平均竞价 + 默认仅降低。
 *
 * 用真实 Vue 3 运行时在 jsdom 里跑 static/index.html，只打桩 fetch：
 *   1. 点「开自动广告」不再直接 confirm 创建，而是弹窗并请求历史平均竞价
 *   2. 有历史竞价的行自动预填（如 18.6）；没有历史竞价的行空着 + 红框 + 禁止提交
 *   3. 手动填写后才允许提交；提交体带 default_bid、include_targeting=false、
 *      竞价策略仅降低，4 组投放不单独下发
 *   4. 统一填入、读取失败兜底、默认竞价策略设置
 *
 * 运行：node tests/test_27_board_auto_ui.js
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
let suggestFail = false;

function json(obj, ok = true) {
  return { ok, status: ok ? 200 : 500, json: async () => obj };
}

const ROWS = [
  { parent_sku: 'rs175', parent_asin: 'B0RS175AAA', msku: 'rs175-BK',
    title: '矮桌 折叠 轻量', raw_title: '折りたたみテーブル 軽量 矮桌', image_url: '',
    status_label: '在售', child_count: 2, price: 2000,
    ad_cost: 900, qty: 4, orders: 3, yday_cost: 120, today_cost: 60,
    sales: 6000, sales_estimated: false, ad_sales: 6000,
    acos: 0.15, tacos: 0.15, unit_cost: 0, has_cost: false,
    profit: 3100, profit_base: 3100, profit_rate: 0.5167, profit_source: 'sellfox',
    ad_state: 'enabled', ad_enabled: true, ad_total: 2, auto_count: 1, manual_count: 1,
    other_count: 0, business_count: 0, ad_cost_on: 900, campaigns: [] },
  { parent_sku: 'rs888', parent_asin: 'B0RS888CCC', msku: 'rs888-GY',
    title: '收纳箱 大容量', raw_title: '収納ボックス 大容量 收纳箱', image_url: '',
    status_label: '在售', child_count: 1, price: 4000,
    ad_cost: 0, qty: 0, orders: 0, yday_cost: 0, today_cost: 0,
    sales: 0, sales_estimated: false, ad_sales: 0,
    acos: null, tacos: null, unit_cost: 0, has_cost: false,
    profit: 0, profit_base: 0, profit_rate: null, profit_source: 'sellfox',
    ad_state: 'none', ad_enabled: false, ad_total: 0, auto_count: 0, manual_count: 0,
    other_count: 0, business_count: 0, ad_cost_on: 0, campaigns: [] },
];

function makeFetch() {
  return async (url, opts) => {
    const u = String(url);
    const method = (opts && opts.method) || 'GET';
    calls.push({ url: u, method, body: (opts && opts.body) || '' });
    if (u.startsWith('/api/shops')) {
      return json({ shops: [{ shop_id: '563248', shop_name: '演示店-JP', alias: '' }],
                    accounts: [], active_account: '' });
    }
    if (u.includes('/api/product-board/rows')) {
      return json({
        ok: true, shop_id: '563248',
        period: { preset: 'last30', start: '2026-11-17', end: '2026-12-16',
                  days: 30, label: '2026-11-17 ~ 2026-12-16' },
        rows: JSON.parse(JSON.stringify(ROWS)),
        summary: { total: 2, sold: 1, zero_qty: 1, burn_no_sale: 0, wasted_cost: 0,
                   total_cost: 900, total_sales: 6000, with_cost: 0, profit: 3100,
                   profit_rate: 0.5, today_cost: 60, yday_cost: 120 },
        warnings: [], cached: false, generated_at: '2026-12-16T10:00:00',
      });
    }
    if (u.endsWith('/api/product-board/suggest-bids')) {
      if (suggestFail) return json({ ok: false, error: 'ERP 连接失败' }, false);
      const body = JSON.parse((opts && opts.body) || '{}');
      const items = (body.parent_skus || []).map(sku => (
        sku === 'rs175'
          ? { parent_sku: sku, has_history: true, avg_bid: 18.6, campaign_count: 3,
              bid_count: 12, spend_total: 5200, reason: '' }
          : { parent_sku: sku, has_history: false, avg_bid: null, campaign_count: 0,
              bid_count: 0, spend_total: 0, reason: '近一年没有自动广告记录' }
      ));
      return json({ ok: true, shop_id: body.shop_id,
                    range: { start: '2025-12-16', end: '2026-12-16', days: 365 },
                    items, warnings: [] });
    }
    if (u.endsWith('/api/ad-copy/create-auto-ad')) {
      const body = JSON.parse((opts && opts.body) || '{}');
      return json({
        ok: true, shop_id: body.shop_id, parent_sku: body.parent_sku,
        campaign_name: body.campaign_name || `${body.parent_sku}_自动_20261216`,
        success: true, campaign_id: 'new_' + body.parent_sku, product_count: 1,
        daily_budget: body.daily_budget, default_bid: body.default_bid,
        strategy: body.strategy, errors: [], local_saved: true,
      });
    }
    if (u.includes('/api/product-board/campaigns')) {
      return json({ ok: true, shop_id: '563248', parent_sku: 'rs175', campaigns: [] });
    }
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
  console.log('v2.30 前端验收：产品总览开自动广告（历史平均竞价 + 默认仅降低）');
  console.log('='.repeat(78));
  const vm = window.__vm;
  if (!vm) { console.log('  [FAIL] 未能获取 Vue 组件实例'); process.exit(1); }
  await sleep(150);
  const doc = window.document;

  console.log('\n[1] 默认竞价策略：仅降低');
  check('自动广告设置默认竞价策略 = 仅降低',
        vm.settings.bidding_strategy === 'Dynamic bids - down only',
        String(vm.settings.bidding_strategy));

  console.log('\n[2] 打开弹窗：读取历史平均竞价并预填');
  await vm.switchTab('board');
  await sleep(120);
  check('产品总览加载到 2 个父体', vm.boardRows.length === 2,
        String(vm.boardRows.length));
  vm.boardSelected = ['rs175', 'rs888'];
  const confirmBefore = window.confirm;
  let confirmCalled = 0;
  window.confirm = () => { confirmCalled++; return true; };
  await vm.boardOpenAuto();
  await sleep(60);
  check('不再用 window.confirm 直接开', confirmCalled === 0);
  check('弹窗打开', vm.boardAutoOpen === true && !!doc.querySelector('#board-auto-modal'));
  const sbCalls = calls.filter(x => x.url.endsWith('/api/product-board/suggest-bids'));
  const sbBody = sbCalls.length ? JSON.parse(sbCalls[sbCalls.length - 1].body || '{}') : {};
  check('请求历史平均竞价带上店铺与勾选父体',
        sbCalls.length === 1 && sbBody.shop_id === '563248' &&
        (sbBody.parent_skus || []).join(',') === 'rs175,rs888', JSON.stringify(sbBody));
  const it175 = vm.boardAutoItems.find(x => x.parent_sku === 'rs175');
  const it888 = vm.boardAutoItems.find(x => x.parent_sku === 'rs888');
  check('有历史竞价的行自动填入平均竞价 18.6',
        it175 && it175.has_history === true && it175.bid === 18.6 &&
        it175.campaign_count === 3, JSON.stringify(it175));
  check('没有历史竞价的行留空、标记缺填',
        it888 && it888.has_history === false && !it888.bid &&
        vm.boardAutoMissing(it888) === true, JSON.stringify(it888));
  check('缺填计数 = 1 且不能提交',
        vm.boardAutoMissingCount === 1 && vm.boardAutoCanCreate === false);
  const btn = doc.querySelector('#board-auto-confirm');
  check('确认按钮被禁用', !!btn && btn.disabled === true);
  const inputs = [...doc.querySelectorAll('.board-auto-bid-input')];
  const input888 = inputs.find(el => (el.closest('[data-sku]') || {}).dataset &&
                                     el.closest('[data-sku]').dataset.sku === 'rs888');
  const input175 = inputs.find(el => (el.closest('[data-sku]') || {}).dataset &&
                                     el.closest('[data-sku]').dataset.sku === 'rs175');
  check('没有历史竞价的行输入框是红框',
        !!input888 && input888.className.includes('border-rose-500') &&
        input888.className.includes('ring-rose-200'),
        input888 ? input888.className : 'missing');
  check('有历史竞价的行不是红框',
        !!input175 && !input175.className.includes('border-rose-500'));
  check('提示文案写明没有历史竞价', doc.body.textContent.includes('没有历史竞价'));

  const createBefore = calls.filter(x => x.url.endsWith('/api/ad-copy/create-auto-ad')).length;
  await vm.boardConfirmAuto();
  await sleep(30);
  check('缺填时点确认不会发创建请求',
        calls.filter(x => x.url.endsWith('/api/ad-copy/create-auto-ad')).length === createBefore);

  console.log('\n[3] 手动填写后提交：只带默认竞价，4 组投放跟随');
  it888.bid = 22;
  await sleep(30);
  check('填完后可以提交',
        vm.boardAutoMissingCount === 0 && vm.boardAutoCanCreate === true);
  check('红框消失', !doc.querySelector('.board-auto-bid-input.border-rose-500'));
  await vm.boardConfirmAuto();
  await sleep(80);
  const creates = calls.filter(x => x.url.endsWith('/api/ad-copy/create-auto-ad'))
    .map(x => JSON.parse(x.body || '{}'));
  check('逐个创建 2 条自动广告', creates.length === 2, String(creates.length));
  const c175 = creates.find(x => x.parent_sku === 'rs175') || {};
  const c888 = creates.find(x => x.parent_sku === 'rs888') || {};
  check('提交体带上历史平均竞价作为 default_bid',
        c175.default_bid === 18.6 && c888.default_bid === 22,
        JSON.stringify({ a: c175.default_bid, b: c888.default_bid }));
  check('4 组投放不单独下发（include_targeting=false）',
        c175.include_targeting === false && c888.include_targeting === false &&
        c175.bid_close === undefined && c175.bid_loose === undefined);
  check('竞价策略默认仅降低',
        c175.strategy === 'Dynamic bids - down only' &&
        c888.strategy === 'Dynamic bids - down only', String(c175.strategy));
  check('日预算保持 100', c175.daily_budget === 100 && c888.daily_budget === 100);
  check('结果提示已创建 2 条',
        String(vm.boardAutoMsg).includes('已创建 2 条自动广告') &&
        String(vm.boardMsg).includes('已创建 2 条自动广告'), String(vm.boardAutoMsg));
  check('创建完成后弹窗切到「关闭」', vm.boardAutoFinished === true);
  window.confirm = confirmBefore;

  console.log('\n[4] 统一填入');
  vm.boardCloseAuto();
  await sleep(20);
  vm.boardSelected = ['rs175', 'rs888'];
  await vm.boardOpenAuto();
  await sleep(60);
  vm.boardAutoBulkBid = 30;
  vm.boardApplyAutoBulkBid();
  await sleep(20);
  check('统一填入应用到全部父体',
        vm.boardAutoItems.every(x => x.bid === 30) && vm.boardAutoCanCreate === true,
        JSON.stringify(vm.boardAutoItems.map(x => x.bid)));
  vm.boardCloseAuto();

  console.log('\n[5] 读取历史竞价失败：提示并退回手动填写');
  suggestFail = true;
  vm.boardSelected = ['rs175'];
  await vm.boardOpenAuto();
  await sleep(60);
  check('显示读取失败提示',
        String(vm.boardAutoError).includes('读取历史竞价失败') &&
        doc.body.textContent.includes('读取历史竞价失败'),
        String(vm.boardAutoError));
  check('读取失败时全部标红且禁止直接开',
        vm.boardAutoMissingCount === 1 && vm.boardAutoCanCreate === false &&
        doc.body.textContent.includes('红框必填'));
  vm.boardAutoItems[0].bid = 15;
  await sleep(20);
  check('手动填了以后仍可正常提交',
        vm.boardAutoCanCreate === true && vm.boardAutoMissingCount === 0);
  suggestFail = false;
  vm.boardCloseAuto();

  console.log('\n[6] 源码检查：类目投放默认仅降低');
  check('类目投放创建默认策略改为 legacyForSales',
        html.includes("strategy: 'legacyForSales'"));
  check('类目 Bulk 导出默认策略改为仅降低',
        html.includes("bidding_strategy: 'Dynamic bids - down only'"));

  console.log('\n' + '='.repeat(78));
  console.log(`结果：PASS ${OK}  FAIL ${FAIL}`);
  console.log('='.repeat(78));
  process.exit(FAIL ? 1 : 0);
})().catch((e) => {
  console.error('测试运行异常：', e);
  process.exit(1);
});
