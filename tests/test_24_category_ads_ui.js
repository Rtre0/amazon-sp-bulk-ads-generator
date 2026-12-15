/**
 * v2.28 前端验收：出单驱动 · 手动类目投放。
 *
 * 用真实 Vue 3 运行时在 jsdom 里跑 static/index.html，只打桩 fetch：
 *   1. 进 Tab 只读本地缓存（不自动拉出单数据），真实 0 单与未更新「—」区分
 *   2. 主从折叠表格：父行 / 类目子行、类目链接、中文备注、已投放置灰
 *   3. 建议类目 / 手动搜索类目、全局默认参数与逐行覆盖
 *   4. 父级全选 / 半选联动、仅挂载有出单的子体
 *   5. 二次确认 → 逐条创建 → 实时进度 → 失败项一键重试
 *   6. Bulk 导出、防重校验、手动更新出单数据失败不误写 0 单
 *
 * 运行：node tests/test_24_category_ads_ui.js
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

// ---------------------------------------------------------------- 造数据
const SHOPS = [{ shop_id: '100001', shop_name: '演示店-JP', alias: 'A演示店' }];
const PORTFOLIOS = [{ portfolio_id: 'P1', portfolio_name: '高客单' }];
const TODAY = (() => {
  const d = new Date();
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}`;
})();

const BASE_ROWS = [
  {
    parent_sku: 'ff061', title: '陈列架', raw_title: '陈列架 原题',
    image_url: 'https://m.media-amazon.com/images/I/demo.jpg',
    child_count: 3, price: 1200, qty: 12, orders: 9, cancelled: 0, sales_available: true,
    ad_enabled: null, auto_count: null, manual_count: null,
    cat_manual_count: 0, manual_leaves: [],
    children: [
      { asin: 'B0AAAAAAA1', msku: 'ff061-a', price: 1200, online_status: 'online_amazon', on_sale: true, qty: 10 },
      { asin: 'B0AAAAAAA2', msku: 'ff061-b', price: 1200, online_status: 'online_amazon', on_sale: true, qty: 2 },
      { asin: 'B0AAAAAAA3', msku: 'ff061-c', price: 1100, online_status: 'online_amazon', on_sale: true, qty: 0 },
    ],
  },
  {
    parent_sku: 'zz999', title: '无单商品', raw_title: '', image_url: '',
    child_count: 1, price: 500, qty: 0, orders: 0, cancelled: 0, sales_available: true,
    ad_enabled: null, auto_count: null, manual_count: null,
    cat_manual_count: 1, manual_leaves: ['ゴルフパット練習器具'],
    children: [
      { asin: 'B0BBBBBBB1', msku: 'zz999-a', price: 500, online_status: 'online_amazon', on_sale: true, qty: 0 },
    ],
  },
  {
    parent_sku: 'na001', title: '未更新商品', raw_title: '', image_url: '',
    child_count: 1, price: 0, qty: null, orders: null, cancelled: null, sales_available: false,
    ad_enabled: null, auto_count: null, manual_count: null,
    cat_manual_count: 0, manual_leaves: [],
    children: [
      { asin: 'B0CCCCCCC1', msku: 'na001-a', price: 0, online_status: 'online_amazon', on_sale: true, qty: null },
    ],
  },
];

const AD_ROWS = BASE_ROWS.map(r => {
  if (r.parent_sku === 'ff061') {
    return { ...r, ad_enabled: true, auto_count: 1, manual_count: 2, cat_manual_count: 0, manual_leaves: [] };
  }
  if (r.parent_sku === 'zz999') {
    return { ...r, ad_enabled: true, auto_count: 0, manual_count: 0, cat_manual_count: 1, manual_leaves: ['ゴルフパット練習器具'] };
  }
  return { ...r, ad_enabled: false, auto_count: 0, manual_count: 0, cat_manual_count: 0, manual_leaves: [] };
});

const CATS = {
  ff061: [
    { category_id: '251692011', name: '手動ロースター', path: '/ホーム＆キッチン/キッチン用品/手動ロースター', leaf: '手動ロースター', zh_note: '手动 烤炉', amazon_url: 'https://www.amazon.co.jp/s?rh=n%3A251692011' },
    { category_id: '123456789', name: 'バーベキューグリル', path: '/ホーム＆キッチン/バーベキューグリル', leaf: 'バーベキューグリル', zh_note: '', amazon_url: 'https://www.amazon.co.jp/s?rh=n%3A123456789' },
  ],
  zz999: [
    { category_id: '999999999', name: 'ゴルフパット練習器具', path: '/スポーツ＆アウトドア/ゴルフ/ゴルフパット練習器具', leaf: 'ゴルフパット練習器具', zh_note: '', amazon_url: 'https://www.amazon.co.jp/s?rh=n%3A999999999' },
  ],
  na001: [],
};

const SEARCH_ROWS = [
  { category_id: '888888888', name: 'ゴルフ練習器具', path: '/スポーツ＆アウトドア/ゴルフ/ゴルフ練習器具', leaf: 'ゴルフ練習器具', zh_note: '高尔夫 练习', amazon_url: 'https://www.amazon.co.jp/s?rh=n%3A888888888' },
];

const calls = [];
let createRound = 0;
let syncFail = false;
let createFailOnce = true;

function json(obj, ok = true) {
  return {
    ok,
    status: ok ? 200 : 500,
    json: async () => obj,
    blob: async () => ({ size: 10 }),
  };
}

function makeFetch() {
  return async (url, opts) => {
    const u = String(url);
    const method = (opts && opts.method) || 'GET';
    let body = null;
    if (opts && opts.body) { try { body = JSON.parse(opts.body); } catch (e) { body = null; } }
    calls.push({ url: u, method, body });

    if (u === '/api/shops') return json({ shops: SHOPS });
    if (u.includes('/portfolios')) return json({ ok: true, portfolios: PORTFOLIOS });

    if (u.startsWith('/api/category-ads/overview')) {
      const withAds = u.includes('with_ads=1');
      const rows = withAds ? AD_ROWS : BASE_ROWS;
      return json({
        ok: true, shop_id: '100001',
        range: { start: '2026-09-11', end: '2026-10-10' },
        cache: {
          exists: true, updated_at: '2026-10-10 09:00:00',
          start: '2026-09-11', end: '2026-10-10',
          summary: { total: 2, total_sales: 12345 },
          latest: { updated_at: '2026-10-10 09:00:00', start: '2026-09-11', end: '2026-10-10' },
        },
        rows: rows.map(r => ({ ...r, children: (r.children || []).map(c => ({ ...c })) })),
        total: rows.length,
        ads: withAds
          ? {
            with_ads: true, coverage_ready: true, campaign_index_ready: true, campaign_count: 2,
            campaign_names: ['zz999_无单商品_手动类目_ゴルフパット練習器具_20261001'],
            error: '',
          }
          : { with_ads: false, coverage_ready: false, campaign_index_ready: false, campaign_count: 0, campaign_names: [], error: '' },
      });
    }
    if (u.includes('/api/category-ads/sync-sales')) {
      if (syncFail) return json({ detail: '当前赛狐账号没有店铺 100001 的访问权限，无法读取该店铺数据' }, false);
      return json({ ok: true, shop_id: '100001', start: '2026-09-11', end: '2026-10-10', updated_at: '2026-10-10 10:00:00', payload: {} });
    }
    if (u.includes('/api/category-ads/suggest')) {
      const skus = (body && body.parent_skus) || [];
      const results = {};
      skus.forEach(sku => {
        results[sku] = {
          asin: (BASE_ROWS.find(r => r.parent_sku === sku) || {}).children?.[0]?.asin || '',
          asin_source: sku === 'ff061' ? 'top_sale' : 'first_on_sale',
          child_qty: sku === 'ff061' ? 10 : 0,
          categories: (CATS[sku] || []).map(c => ({ ...c })),
          error: (CATS[sku] || []).length ? '' : '赛狐没有返回该 ASIN 的建议类目',
        };
      });
      return json({ ok: true, shop_id: '100001', results });
    }
    if (u.includes('/api/category-ads/search-category')) {
      const kw = body && body.keyword;
      const rows = kw === 'ゴルフ' ? SEARCH_ROWS.map(r => ({ ...r })) : [
        { category_id: '777777777', name: '追加类目', path: '/追加类目', leaf: '追加类目', zh_note: '', amazon_url: 'https://www.amazon.co.jp/s?rh=n%3A777777777' },
      ];
      return json({ ok: true, shop_id: '100001', keyword: kw, rows, total: rows.length, page_no: 1 });
    }
    if (u.includes('/api/category-ads/create')) {
      const items = (body && body.items) || [];
      if (body && body.refresh_index === true) createRound += 1;
      const results = items.map(it => {
        const bad = createFailOnce && createRound === 1 && it.category_id === '123456789';
        return {
          index: 0, key: it.key, parent_sku: it.parent_sku, category_id: it.category_id,
          category_name: it.category_name, campaign_name: it.campaign_name,
          success: !bad, campaign_id: bad ? '' : 'C' + it.category_id,
          errors: bad ? ['赛狐返回：创建失败（模拟）'] : [],
          error: bad ? '赛狐返回：创建失败（模拟）' : '',
        };
      });
      return json({ ok: true, shop_id: '100001', summary: { total: results.length, success: results.filter(r => r.success).length, failed: results.filter(r => !r.success).length }, results });
    }
    if (u.includes('/api/category-ads/export-bulk')) {
      return json({ ok: true });
    }
    if (u.includes('/api/category-ads/refresh-ads')) {
      return json({
        ok: true, shop_id: '100001', coverage_ok: true, coverage_error: '',
        campaign_ok: true, campaign_count: 3,
        campaign_names: ['zz999_无单商品_手动类目_ゴルフパット練習器具_20261001'],
        campaign_error: '',
        manual_by_parent: { zz999: ['ゴルフパット練習器具'] },
        manual_enabled_counts: { zz999: 1 },
      });
    }
    // 未打桩的接口一律返回失败
    return json({ detail: 'unhandled ' + u }, false);
  };
}

// ---------------------------------------------------------------- 构造 jsdom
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
  },
});

const { window } = dom;
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

(async () => {
  console.log('='.repeat(78));
  console.log('v2.28 前端验收：出单驱动 · 手动类目投放');
  console.log('='.repeat(78));

  const vm = window.__vm;
  if (!vm) { console.log('  [FAIL] 未能获取 Vue 组件实例'); process.exit(1); }
  await sleep(100);

  const navBtns = [...window.document.querySelectorAll('nav button')].map(b => b.textContent.trim());
  console.log('\n[1] 入口与本地缓存优先');
  check('导航里有「出单类目投放」', navBtns.some(t => t.includes('出单类目投放')), JSON.stringify(navBtns));
  check('默认不在该页', vm.activeTab === 'auto', vm.activeTab);

  calls.length = 0;
  await vm.switchTab('catAds');
  await sleep(160);
  check('切到出单类目投放页', vm.activeTab === 'catAds');
  check('店铺自动选中', vm.caShopId === '100001', vm.caShopId);
  check('进页没有自动拉取出单数据', !calls.some(c => c.url.includes('/sync-sales')),
    JSON.stringify(calls.map(c => c.url)));
  check('进页读了本地 overview', calls.some(c => c.url.startsWith('/api/category-ads/overview')));
  check('父体行已载入 3 行', vm.caRows.length === 3, String(vm.caRows.length));
  check('本地缓存元信息带过来', vm.caCache.exists === true && !!vm.caCache.updated_at, JSON.stringify(vm.caCache));
  check('广告状态后台补齐', vm.caRows.find(r => r.parent_sku === 'ff061').ad_enabled === true,
    JSON.stringify(vm.caRows.map(r => [r.parent_sku, r.ad_enabled])));

  console.log('\n[2] 主从折叠表格渲染');
  const table = window.document.querySelector('#ca-table');
  check('主表渲染出来', !!table);
  const heads = table ? [...table.querySelectorAll('thead th')].map(th => th.textContent.replace(/[↓↑]/g, '').trim()) : [];
  check('表头含父 SKU', heads.some(h => h.replace(/\s/g, '') === '父SKU'), JSON.stringify(heads));
  check('表头含清洗后品名', heads.includes('清洗后品名'), JSON.stringify(heads));
  check('表头含广告状态', heads.includes('广告状态'), JSON.stringify(heads));
  check('表头含客单均价', heads.includes('客单均价'), JSON.stringify(heads));
  check('表头含出单数量', heads.some(h => h.includes('出单数量')), JSON.stringify(heads));
  check('表头含类目概况', heads.includes('类目概况'), JSON.stringify(heads));

  const parentRows = () => [...table.querySelectorAll('tbody > tr')].filter(tr => tr.querySelectorAll('td').length >= 10);
  check('父行渲染 3 行', parentRows().length === 3, String(parentRows().length));

  // 出单数量列是第 9 个 td（0=展开 1=勾选 2=图片 3=父SKU 4=品名 5=子体数 6=广告状态 7=客单均价 8=出单数量）
  const qtyCells = parentRows().map(tr => tr.querySelectorAll('td')[8].textContent.trim());
  const skuOrder = parentRows().map(tr => tr.querySelectorAll('td')[3].textContent.trim());
  check('默认按出单量降序：ff061 在最前', skuOrder[0].includes('ff061'), JSON.stringify(skuOrder));
  check('出单 12 显示 12', qtyCells[0] === '12', JSON.stringify(qtyCells));
  check('真实 0 单显示 0', qtyCells[1] === '0', JSON.stringify(qtyCells));
  check('未更新显示「—」而不是 0', qtyCells[2] === '—', JSON.stringify(qtyCells));
  const parentText = parentRows().map(tr => tr.textContent);
  check('广告状态区分自动/手动/手动类目', parentText[0].includes('自动 1') && parentText[0].includes('手动 2') && parentText[0].includes('手动类目 0'), parentText[0]);
  check('已开手动类目标出数量', parentText[1].includes('手动类目已开 1'), parentText[1]);
  check('客单均价带千分位', parentText[0].includes('1,200'), parentText[0]);
  check('类目概况初始 已选 0 / 共 0', parentText[0].includes('已选 0 / 共 0 个类目'), parentText[0]);

  // 商品图：必须走本地代理 + 懒加载，否则 500+ 行同时请求会把图片代理打满导致整列空白
  const rowImg = parentRows()[0].querySelector('img');
  check('商品图走本地图片代理', !!rowImg && String(rowImg.getAttribute('src')).startsWith('/api/image-proxy?u='),
    rowImg ? rowImg.getAttribute('src') : 'no img');
  check('商品图懒加载（避免整表同时请求）', !!rowImg && rowImg.getAttribute('loading') === 'lazy',
    rowImg ? String(rowImg.getAttribute('loading')) : 'no img');
  check('商品图异步解码', !!rowImg && rowImg.getAttribute('decoding') === 'async');
  if (rowImg) {
    rowImg.dispatchEvent(new window.Event('error'));
    await sleep(40);
    const afterErr = parentRows()[0].querySelector('img');
    check('图片加载失败时降级为占位符（不显示破图）', !afterErr, afterErr ? 'img still there' : '');
  }

  console.log('\n[2b] 表头一键展开 / 全部折叠');
  const expandHeadBtn = table.querySelector('thead th:first-child button');
  check('表头「展开」是可点击按钮', !!expandHeadBtn && expandHeadBtn.textContent.includes('展开'),
    expandHeadBtn ? expandHeadBtn.textContent.trim() : 'no button');
  check('初始为未展开状态', vm.caAllExpanded === false);
  calls.length = 0;
  expandHeadBtn.click();
  await sleep(160);
  check('点表头展开按钮后全部父体都展开', vm.caFilteredRows.every(r => r._expanded),
    JSON.stringify(vm.caFilteredRows.map(r => [r.parent_sku, r._expanded])));
  const expandAllCall = calls.find(c => c.url.includes('/suggest'));
  check('一键展开同时自动拉取未加载的建议类目',
    !!expandAllCall && (expandAllCall.body.parent_skus || []).length === 3,
    expandAllCall ? JSON.stringify(expandAllCall.body.parent_skus) : 'no suggest call');
  check('全部展开后表头提示变为全部折叠', String(expandHeadBtn.getAttribute('title') || '').includes('全部折叠'),
    String(expandHeadBtn.getAttribute('title') || ''));
  expandHeadBtn.click();
  await sleep(60);
  check('再点一次表头按钮全部折叠', vm.caFilteredRows.every(r => !r._expanded),
    JSON.stringify(vm.caFilteredRows.map(r => [r.parent_sku, r._expanded])));

  console.log('\n[3] 批量拉取建议类目');
  calls.length = 0;
  await vm.caFetchSuggestions();
  await sleep(120);
  const suggestCall = calls.find(c => c.url.includes('/suggest'));
  check('发出建议类目请求', !!suggestCall);
  check('请求带 shop_id 与区间', suggestCall && suggestCall.body.shop_id === '100001' && !!suggestCall.body.start && !!suggestCall.body.end,
    JSON.stringify(suggestCall && suggestCall.body));
  const ffRow = vm.caRows.find(r => r.parent_sku === 'ff061');
  const zzRow = vm.caRows.find(r => r.parent_sku === 'zz999');
  const naRow = vm.caRows.find(r => r.parent_sku === 'na001');
  check('ff061 拿到 2 个建议类目', vm.caCatsOf(ffRow).length === 2, String(vm.caCatsOf(ffRow).length));
  check('代表子体 ASIN 来自出单最高的子体', vm.caRowState(ffRow).asin === 'B0AAAAAAA1' && vm.caRowState(ffRow).source === 'top_sale',
    JSON.stringify(vm.caRowState(ffRow)));
  check('ff061 类目带中文备注', vm.caCatsOf(ffRow)[0].zh_note === '手动 烤炉', vm.caCatsOf(ffRow)[0].zh_note);
  check('类目名带亚马逊日本站链接', vm.caCatsOf(ffRow)[0].amazon_url === 'https://www.amazon.co.jp/s?rh=n%3A251692011',
    vm.caCatsOf(ffRow)[0].amazon_url);
  const expectedName = `ff061_陈列架_手动类目_手動ロースター_${TODAY}`;
  check('活动名符合命名规范', vm.caCatsOf(ffRow)[0].campaign_name === expectedName, vm.caCatsOf(ffRow)[0].campaign_name);
  check('已投放类目识别为已投放', vm.caCatDeployed(zzRow, vm.caCatsOf(zzRow)[0]) === true);
  check('已投放类目不可勾选', vm.caCatSelectable(zzRow, vm.caCatsOf(zzRow)[0]) === false);
  check('无建议类目的父体给出错误文案', (vm.caRowState(naRow).error || '').includes('没有返回该 ASIN'), vm.caRowState(naRow).error);

  console.log('\n[4] 展开子行与类目渲染');
  vm.caToggleExpand(ffRow);
  await sleep(60);
  const subRows = [...table.querySelectorAll('tbody > tr')].filter(tr => tr.querySelectorAll('td').length === 1);
  check('展开后出现子行（2 类目 + 1 底部操作行）', subRows.length === 3, String(subRows.length));
  const subText = subRows.map(tr => tr.textContent);
  check('子行渲染日文类目名', subText[0].includes('手動ロースター'), subText[0]);
  check('子行渲染完整类目路径', subText[0].includes('/ホーム＆キッチン/キッチン用品/手動ロースター'), subText[0]);
  const catLink = subRows[0].querySelector('a');
  check('类目名是超链接', catLink && catLink.getAttribute('href') === 'https://www.amazon.co.jp/s?rh=n%3A251692011',
    catLink ? catLink.getAttribute('href') : '');
  check('底部有搜索添加类目按钮', subText[2].includes('搜索/添加其他类目'), subText[2]);

  vm.caToggleExpand(zzRow);
  await sleep(60);
  const zzSub = [...table.querySelectorAll('tbody > tr')].filter(tr => tr.textContent.includes('ゴルフパット練習器具'));
  const zzCatRow = zzSub.find(tr => tr.querySelectorAll('td').length === 1);
  check('已投放子行标「已投放」', zzCatRow && zzCatRow.textContent.includes('已投放'), zzCatRow ? zzCatRow.textContent : '');
  const zzCb = zzCatRow && zzCatRow.querySelector('input[type=checkbox]');
  check('已投放子行复选框禁用', zzCb && zzCb.disabled === true, zzCb ? String(zzCb.disabled) : 'no cb');
  vm.caToggleExpand(zzRow);
  await sleep(30);

  console.log('\n[5] 全局默认参数与逐行覆盖');
  vm.caDefaultBudget = 200;
  vm.caDefaultBid = 30;
  vm.caApplyGlobalDefaults();
  await sleep(30);
  check('未覆盖行继承全局日预算', vm.caCatsOf(ffRow)[0].budget === 200 && vm.caCatsOf(ffRow)[0].bid === 30,
    JSON.stringify([vm.caCatsOf(ffRow)[0].budget, vm.caCatsOf(ffRow)[0].bid]));
  vm.caCatsOf(ffRow)[0]._budgetCustom = true;
  vm.caCatsOf(ffRow)[0].budget = 333;
  vm.caDefaultBudget = 150;
  vm.caApplyGlobalDefaults();
  await sleep(20);
  check('逐行覆盖过的预算不再被全局覆盖', vm.caCatsOf(ffRow)[0].budget === 333, String(vm.caCatsOf(ffRow)[0].budget));
  check('未覆盖的另一个类目跟随全局', vm.caCatsOf(ffRow)[1].budget === 150, String(vm.caCatsOf(ffRow)[1].budget));

  console.log('\n[6] 父级勾选 / 半选联动');
  vm.caToggleParent(ffRow, { target: { checked: true } });
  await sleep(30);
  check('父级勾选后两个类目都选中', vm.caCatsOf(ffRow).every(c => c.selected), JSON.stringify(vm.caCatsOf(ffRow).map(c => c.selected)));
  check('父级全选状态', vm.caParentAllSelected(ffRow) === true);
  check('未全选时不是半选', vm.caParentPartial(ffRow) === false);
  vm.caCatsOf(ffRow)[1].selected = false;
  await sleep(30);
  check('取消一个后变为半选', vm.caParentPartial(ffRow) === true && vm.caParentAllSelected(ffRow) === false);
  check('已选活动数 1 / 父体数 1', vm.caSelectedCatCount === 1 && vm.caSelectedParentCount === 1,
    `${vm.caSelectedCatCount}/${vm.caSelectedParentCount}`);
  check('类目概况实时更新', parentRows().some(tr => tr.textContent.includes('已选 1 / 共 2 个类目')),
    parentRows().map(tr => tr.textContent).join(' | '));

  console.log('\n[7] 搜索添加其他类目');
  vm.caOpenSearch('na001');
  await sleep(20);
  check('搜索弹层打开', vm.caSearchOpen === 'na001');
  vm.caSearchKeyword = 'ゴルフ';
  await vm.caDoSearch();
  await sleep(80);
  check('搜索返回 1 条类目', vm.caSearchRows.length === 1 && vm.caSearchTotal === 1, JSON.stringify(vm.caSearchRows));
  vm.caAddSearchCat(vm.caSearchRows[0]);
  await sleep(40);
  check('类目已添加到父体', vm.caCatsOf(naRow).length === 1 && vm.caCatsOf(naRow)[0].custom === true);
  check('手动添加的类目默认勾选', vm.caCatsOf(naRow)[0].selected === true);
  check('添加后弹层关闭', vm.caSearchOpen === '');

  console.log('\n[8] 仅挂载有出单的子体');
  vm.caOnlySoldChildren = false;
  await sleep(20);
  check('默认挂载全部在售子体（3 个）', vm.caRows[0].children.length === 3);
  vm.caOnlySoldChildren = true;
  await sleep(20);
  vm.caCatsOf(ffRow)[0].selected = true;
  vm.caCatsOf(ffRow)[1].selected = false;
  vm.caCatsOf(naRow)[0].selected = false;
  vm.caOpenConfirm();
  await sleep(30);
  check('二次确认弹窗打开', vm.caConfirmOpen === true);
  check('确认清单 1 条活动 / 1 个父体', vm.caConfirmItems.length === 1 && vm.caConfirmParents === 1,
    `${vm.caConfirmItems.length}/${vm.caConfirmParents}`);
  const ffItem = vm.caConfirmItems.find(it => it.parent_sku === 'ff061');
  check('仅挂载有出单的子体后只带 2 个子体', ffItem && ffItem.children.length === 2,
    JSON.stringify(ffItem && ffItem.children));
  check('确认清单带类目与预算', ffItem && ffItem.category_id === '251692011' && ffItem.budget === 333,
    JSON.stringify(ffItem && { cid: ffItem.category_id, budget: ffItem.budget }));
  check('确认合计日预算 = 333', vm.caConfirmBudget === 333, String(vm.caConfirmBudget));
  check('仅挂载有出单的子体时无出单父体不可选', vm.caCatSelectable(naRow, vm.caCatsOf(naRow)[0]) === false);
  vm.caConfirmOpen = false;
  vm.caOnlySoldChildren = false;
  await sleep(30);
  check('取消开关后无出单父体恢复可选', vm.caCatSelectable(naRow, vm.caCatsOf(naRow)[0]) === true);
  vm.caCatsOf(ffRow)[0].selected = false;
  vm.caCatsOf(naRow)[0].selected = true;
  await sleep(20);

  console.log('\n[9] Bulk 导出');
  vm.caCatsOf(ffRow)[0].selected = true;
  await sleep(20);
  calls.length = 0;
  await vm.caExportBulk();
  await sleep(80);
  const expCall = calls.find(c => c.url.includes('/export-bulk'));
  check('发出导出请求', !!expCall);
  const expCamps = (expCall && expCall.body.campaigns) || [];
  check('导出活动数 = 勾选数', expCamps.length === vm.caSelectedCatCount, `${expCamps.length}/${vm.caSelectedCatCount}`);
  check('导出活动带 categories 类目行', expCamps[0] && expCamps[0].categories && expCamps[0].categories[0].category_id,
    JSON.stringify(expCamps[0] && expCamps[0].categories));
  check('导出活动带子体 children', expCamps.some(c => c.parent_sku === 'ff061' && c.children.length === 3),
    JSON.stringify(expCamps.map(c => [c.parent_sku, c.children.length])));
  check('导出 settings 带组合', expCall && expCall.body.settings && 'portfolio_id' in expCall.body.settings);

  console.log('\n[10] 接口直接创建（逐条提交 + 失败重试）');
  calls.length = 0;
  vm.caCatsOf(ffRow)[0].selected = true;
  vm.caCatsOf(ffRow)[1].selected = true;
  vm.caCatsOf(naRow)[0].selected = true;
  await sleep(30);
  check('已选 3 个活动 / 2 个父体', vm.caSelectedCatCount === 3 && vm.caSelectedParentCount === 2,
    `${vm.caSelectedCatCount}/${vm.caSelectedParentCount}`);
  const createBtn = [...window.document.querySelectorAll('button')]
    .find(b => b.textContent.includes('接口直接创建'));
  check('按钮实时显示计数', createBtn && createBtn.textContent.includes('3 个活动') && createBtn.textContent.includes('2 个父体'),
    createBtn ? createBtn.textContent.trim() : '');

  vm.caOpenConfirm();
  await sleep(30);
  check('二次确认清单 3 条', vm.caConfirmItems.length === 3, String(vm.caConfirmItems.length));
  await vm.caConfirmCreate();
  await sleep(160);
  const createCalls = calls.filter(c => c.url.includes('/api/category-ads/create'));
  check('逐条提交：3 条活动发了 3 次请求', createCalls.length === 3, String(createCalls.length));
  check('第一次带 refresh_index=true，后续 false',
    createCalls[0].body.refresh_index === true && createCalls[1].body.refresh_index === false,
    JSON.stringify(createCalls.map(c => c.body.refresh_index)));
  check('提交体带类目 ID / 预算 / 竞价 / 子体',
    createCalls[0].body.items[0].category_id === '251692011'
    && createCalls[0].body.items[0].budget === 333
    && createCalls[0].body.items[0].children.length === 3,
    JSON.stringify(createCalls[0].body.items[0]));
  check('进度 3/3', vm.caCreateProgress.done === 3 && vm.caCreateProgress.total === 3, JSON.stringify(vm.caCreateProgress));
  check('进度：成功 2 失败 1', vm.caCreateProgress.ok === 2 && vm.caCreateProgress.fail === 1, JSON.stringify(vm.caCreateProgress));
  check('进度条 100%', vm.caCreateProgressPct === 100, String(vm.caCreateProgressPct));
  check('结果列表 3 条', vm.caCreateResults.length === 3, String(vm.caCreateResults.length));
  check('结果文案提示可重试', vm.caCreateMsg.includes('失败 1 个') && vm.caCreateMsg.includes('重试失败'), vm.caCreateMsg);
  check('成功的类目变为已投放并取消勾选',
    vm.caCatsOf(ffRow)[0].deployed === true && vm.caCatsOf(ffRow)[0].selected === false,
    JSON.stringify({ d: vm.caCatsOf(ffRow)[0].deployed, s: vm.caCatsOf(ffRow)[0].selected }));
  check('失败的类目记录错误原因', (vm.caCatsOf(ffRow)[1]._createError || '').includes('模拟'),
    vm.caCatsOf(ffRow)[1]._createError);
  check('失败项队列 1 条', vm.caFailedItems.length === 1 && vm.caFailedItems[0].category_id === '123456789',
    JSON.stringify(vm.caFailedItems.map(x => x.category_id)));
  const retryBtn = [...window.document.querySelectorAll('button')].find(b => b.textContent.includes('重试失败'));
  check('出现「重试失败」按钮', !!retryBtn, retryBtn ? retryBtn.textContent.trim() : '');

  calls.length = 0;
  await vm.caRetryFailed();
  await sleep(140);
  const retryCalls = calls.filter(c => c.url.includes('/api/category-ads/create'));
  check('重试只提交失败的那条', retryCalls.length === 1 && retryCalls[0].body.items[0].category_id === '123456789',
    JSON.stringify(retryCalls.map(c => c.body.items.map(i => i.category_id))));
  check('重试后失败队列清空', vm.caFailedItems.length === 0, String(vm.caFailedItems.length));
  check('重试成功后该类目也变为已投放', vm.caCatsOf(ffRow)[1].deployed === true);
  check('重试后按钮消失', ![...window.document.querySelectorAll('button')].some(b => b.textContent.includes('重试失败')));

  console.log('\n[11] 防重校验');
  // 再搜一个未投放的新类目（已在列表里的类目不能重复添加）
  vm.caOpenSearch('na001');
  vm.caSearchKeyword = '追加';
  await vm.caDoSearch();
  await sleep(60);
  vm.caAddSearchCat(vm.caSearchRows[0]);
  await sleep(30);
  const extraCat = vm.caCatsOf(naRow).find(c => c.category_id === '777777777');
  check('搜索添加了未投放的新类目', !!extraCat && vm.caCatDeployed(naRow, extraCat) === false);
  // 同名活动：把新类目的活动名改成已存在活动名
  extraCat.campaign_name = 'zz999_无单商品_手动类目_ゴルフパット練習器具_20261001';
  await sleep(30);
  check('同名活动标红冲突', vm.caCatConflict(naRow, extraCat) === '同店铺已有同名活动', vm.caCatConflict(naRow, extraCat));
  check('同名活动不可勾选', vm.caCatSelectable(naRow, extraCat) === false);
  extraCat.campaign_name = `na001_未更新商品_手动类目_追加类目_${TODAY}`;
  await sleep(20);
  check('改回合法名字后冲突消失', vm.caCatConflict(naRow, extraCat) === '', vm.caCatConflict(naRow, extraCat));
  // 超过 128 字符
  extraCat._nameCustom = true;
  extraCat.campaign_name = 'x'.repeat(129);
  await sleep(20);
  check('活动名超过 128 字符标红', vm.caCatConflict(naRow, extraCat) === '活动名超过 128 字符');
  extraCat.campaign_name = `na001_未更新商品_手动类目_追加类目_${TODAY}`;
  await sleep(20);

  console.log('\n[12] 手动更新出单数据（失败不误写 0 单）');
  calls.length = 0;
  syncFail = true;
  await vm.caSyncSales();
  await sleep(80);
  check('发出同步请求', calls.some(c => c.url.includes('/sync-sales')));
  check('同步失败给出明确权限原因', (vm.caError || '').includes('访问权限'), vm.caError);
  check('同步失败不改写本地行数据', vm.caRows.find(r => r.parent_sku === 'ff061').qty === 12,
    String(vm.caRows.find(r => r.parent_sku === 'ff061').qty));
  syncFail = false;
  calls.length = 0;
  await vm.caSyncSales();
  await sleep(120);
  const syncCall = calls.find(c => c.url.includes('/sync-sales'));
  check('同步请求体带 shop_id / start / end',
    syncCall && syncCall.body.shop_id === '100001' && !!syncCall.body.start && !!syncCall.body.end,
    JSON.stringify(syncCall && syncCall.body));
  check('同步成功提示更新时间', (vm.caMsg || '').includes('出单数据已更新'), vm.caMsg);
  check('同步后重新读取本地 overview', calls.some(c => c.url.startsWith('/api/category-ads/overview')));

  console.log('\n' + '='.repeat(78));
  console.log(`结果：PASS ${OK}  FAIL ${FAIL}`);
  console.log('='.repeat(78));
  process.exit(FAIL === 0 ? 0 : 1);
})();
