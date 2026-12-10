/**
 * v2.26 前端验收：广告组合客单价排名 · 批量改名。
 *
 * 用真实 Vue 3 运行时在 jsdom 里跑 static/index.html，只打桩 fetch：
 *   1. 进 Tab 自动载入店铺与组合，组合默认全选
 *   2. 生成预览 → 表格 8 列、能改名的默认勾选、问题行标红且不可勾
 *   3. 一键改名 → 只提交勾选行、分批请求体正确、进度与结果文案
 *   4. 失败项出现「重试失败」，重试成功后按钮消失
 *
 * 运行：node tests/test_20_rename_ui.js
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
const PORTFOLIOS = [
  { portfolio_id: 'P1', portfolio_name: '高客单' },
  { portfolio_id: 'P2', portfolio_name: '低客单' },
];

const PREVIEW_ROWS = [
  {
    portfolio_id: 'P1', portfolio_name: '高客单', campaign_id: 'c1', internal_id: 'i1',
    state: 'enabled', old_name: 'aaa_甲_高客单_20261201',
    parent_sku: 'aaa', parent_count: 1, median_price: 99082, price_samples: 3,
    start_date: '20261201', product_name: '甲', belongs: '高客单', date: '20261201',
    suffix: '', rank: 1, rank_width: 2, new_name: '01_aaa_甲_高客单_20261201',
    ok: true, skip_reason: '', conflict: '', unchanged: false, selectable: true,
  },
  {
    portfolio_id: 'P1', portfolio_name: '高客单', campaign_id: 'c2', internal_id: 'i2',
    state: 'paused', old_name: 'bbb_乙_高客单_20261120',
    parent_sku: 'bbb', parent_count: 1, median_price: 3000, price_samples: 2,
    start_date: '20261120', product_name: '乙', belongs: '高客单', date: '20261120',
    suffix: '', rank: 2, rank_width: 2, new_name: '02_bbb_乙_高客单_20261120',
    ok: true, skip_reason: '', conflict: '', unchanged: false, selectable: true,
  },
  {
    portfolio_id: 'P1', portfolio_name: '高客单', campaign_id: 'c3', internal_id: 'i3',
    state: 'enabled', old_name: '03_ccc_丙_高客单_20261101',
    parent_sku: 'ccc', parent_count: 1, median_price: 800, price_samples: 1,
    start_date: '20261101', product_name: '丙', belongs: '高客单', date: '20261101',
    suffix: '', rank: 3, rank_width: 2, new_name: '03_ccc_丙_高客单_20261101',
    ok: true, skip_reason: '', conflict: '', unchanged: true, selectable: false,
  },
  {
    portfolio_id: 'P1', portfolio_name: '高客单', campaign_id: 'c4', internal_id: 'i4',
    state: 'enabled', old_name: 'ddd_丁_高客单_20261001',
    parent_sku: 'ddd', parent_count: 1, median_price: 500, price_samples: 1,
    start_date: '20261001', product_name: '丁', belongs: '高客单', date: '20261001',
    suffix: '', rank: 4, rank_width: 2, new_name: '04_ddd_丁_高客单_20261001',
    ok: true, skip_reason: '', conflict: '同店铺已有同名活动', unchanged: false, selectable: false,
  },
  {
    portfolio_id: 'P1', portfolio_name: '高客单', campaign_id: 'c5', internal_id: 'i5',
    state: 'enabled', old_name: 'zln016-水槽-20260317',
    parent_sku: '', parent_count: 0, median_price: null, price_samples: 0,
    start_date: '20260317', product_name: '', belongs: '高客单', date: '20260317',
    suffix: '', rank: 0, rank_width: 1, new_name: '',
    ok: false, skip_reason: '未识别到父 SKU（商品库没有 zln016，请先同步商品）',
    conflict: '', unchanged: false, selectable: false,
  },
];

const SUMMARY = {
  total: 5, ranked: 4, selectable: 2, unchanged: 1, conflict: 1,
  no_parent: 1, multi_parent: 0, no_price: 0, paused: 1,
};

const calls = [];
let applyRound = 0;

function json(obj, ok = true) {
  return { ok, status: ok ? 200 : 500, json: async () => obj };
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
    if (u.includes('/api/portfolio-rename/preview')) {
      return json({
        ok: true, shop_id: '100001', campaigns: 5,
        rows: PREVIEW_ROWS.map(r => ({ ...r })), summary: SUMMARY, warning: '',
      });
    }
    if (u.includes('/api/portfolio-rename/apply')) {
      applyRound += 1;
      const items = (body && body.items) || [];
      const success = [];
      const failed = [];
      items.forEach((it, idx) => {
        // 第一轮故意让最后一条失败，用来验证「重试失败」
        const bad = applyRound === 1 && idx === items.length - 1;
        (bad ? failed : success).push({ ...it, ok: !bad, error: bad ? '对象不存在' : '' });
      });
      return json({ ok: failed.length === 0, batch_id: 'B1', total: items.length, success, failed });
    }
    // 未打桩的接口一律返回失败：各模块的加载函数都会先判 res.ok，
    // 返回「成功但没有字段」会让模板读 undefined.length 直接炸掉渲染。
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
    win.confirm = () => true;          // 确认框一律同意
  },
});

const { window } = dom;
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

(async () => {
  console.log('='.repeat(78));
  console.log('v2.26 前端验收：广告组合客单价排名 · 批量改名');
  console.log('='.repeat(78));

  const vm = window.__vm;
  if (!vm) { console.log('  [FAIL] 未能获取 Vue 组件实例'); process.exit(1); }
  await sleep(80);

  const navBtns = [...window.document.querySelectorAll('nav button')].map(b => b.textContent.trim());
  console.log('\n[1] 入口');
  check('导航里有「组合改名」', navBtns.some(t => t.includes('组合改名')), JSON.stringify(navBtns));
  check('默认不在该页', vm.activeTab === 'auto', vm.activeTab);

  console.log('\n[2] 切页自动载入店铺与组合');
  await vm.switchTab('rename');
  await sleep(120);
  check('切到组合改名页', vm.activeTab === 'rename');
  check('店铺已选中', vm.rnShopId === '100001', vm.rnShopId);
  check('组合已载入', vm.rnPortfolios.length === 2, JSON.stringify(vm.rnPortfolios));
  check('组合默认全选', vm.rnSelectedPortfolios.length === 2, JSON.stringify(vm.rnSelectedPortfolios));

  const chipLabels = [...window.document.querySelectorAll('label')]
    .map(l => l.textContent.trim()).filter(t => t === '高客单' || t === '低客单');
  check('组合勾选项渲染出来', chipLabels.length === 2, JSON.stringify(chipLabels));

  console.log('\n[3] 生成预览');
  await vm.rnPreview();
  await sleep(120);
  check('预览行数', vm.rnRows.length === 5, String(vm.rnRows.length));
  check('默认勾选 = 可改名的两条', vm.rnSelectedCount === 2, String(vm.rnSelectedCount));
  check('问题行默认不勾', vm.rnRows.filter(r => r._sel).length === 2);
  check('汇总带过来', vm.rnSummary.ranked === 4 && vm.rnSummary.no_parent === 1,
    JSON.stringify(vm.rnSummary));

  // 页面上有多个 Tab 的表格（v-show 只是隐藏，DOM 仍在），
  // 必须按「新排名」表头反查，否则会取到产品总览的空表。
  const rnTable = [...window.document.querySelectorAll('table')]
    .find(t => [...t.querySelectorAll('thead th')].some(th => th.textContent.trim() === '新排名'));
  check('预览表渲染出来', !!rnTable);

  const heads = rnTable ? [...rnTable.querySelectorAll('thead th')].map(th => th.textContent.trim()) : [];
  check('表头 8 列', heads.length === 8, JSON.stringify(heads));
  check('表头含新排名', heads.includes('新排名'), JSON.stringify(heads));
  check('表头含客单价中位数', heads.some(h => h.includes('客单价中位数')), JSON.stringify(heads));
  check('表头含父 SKU', heads.some(h => h.replace(/\s/g, '') === '父SKU'), JSON.stringify(heads));

  const tbody = rnTable && rnTable.querySelector('tbody');
  check('表格真渲染出 5 行', tbody && tbody.querySelectorAll('tr').length === 5,
    tbody ? String(tbody.querySelectorAll('tr').length) : 'no tbody');

  const rowText = [...tbody.querySelectorAll('tr')].map(tr => tr.textContent);
  check('新名字渲染出来', rowText.some(t => t.includes('01_aaa_甲_高客单_20261201')));
  // 排名列是第 6 个 td（0=勾选框, 1=组合, 2=原名, 3=父SKU, 4=中位数, 5=排名）。
  // 不能用整行文本正则判排名：排名单元格与新活动名相邻，中间没有词边界。
  const firstRow = tbody.querySelectorAll('tr')[0];
  const rankCell = firstRow && firstRow.querySelectorAll('td')[5];
  check('排名列显示 1', rankCell && rankCell.textContent.trim() === '1',
    rankCell ? JSON.stringify(rankCell.textContent.trim()) : 'no cell');
  check('中位数带千分位', rowText.some(t => t.includes('99,082')), rowText[0]);
  check('「无变化」行有提示', rowText.some(t => t.includes('无变化')));
  check('重名行标红文案', rowText.some(t => t.includes('同店铺已有同名活动')));
  check('未识别父体文案', rowText.some(t => t.includes('商品库没有 zln016')));

  const trs = [...tbody.querySelectorAll('tr')];
  const badRow = trs.find(tr => tr.textContent.includes('商品库没有 zln016'));
  check('问题行有红底样式', badRow && badRow.className.includes('rose'), badRow ? badRow.className : '');
  const cbs = [...tbody.querySelectorAll('input[type=checkbox]')];
  check('问题行复选框禁用', cbs[4] && cbs[4].disabled === true, cbs[4] ? String(cbs[4].disabled) : '');
  check('可改名行复选框可用', cbs[0] && cbs[0].disabled === false, cbs[0] ? String(cbs[0].disabled) : '');

  console.log('\n[4] 一键改名（分批提交）');
  calls.length = 0;
  await vm.rnApply();
  await sleep(150);
  const applyCalls = calls.filter(c => c.url.includes('/apply'));
  check('只发了一次改名请求', applyCalls.length === 1, String(applyCalls.length));
  const items = (applyCalls[0] && applyCalls[0].body.items) || [];
  check('只提交勾选的两条', items.length === 2, JSON.stringify(items.map(i => i.campaign_id)));
  check('提交体带内部 ID', items[0] && items[0].internal_id === 'i1', JSON.stringify(items[0]));
  check('提交体带新名字', items[0] && items[0].new_name === '01_aaa_甲_高客单_20261201');
  check('提交体带旧名字（便于日志回滚）', items[0] && items[0].old_name === 'aaa_甲_高客单_20261201');
  check('提交体带 shop_id', applyCalls[0] && applyCalls[0].body.shop_id === '100001');
  check('提交体带 batch_id', applyCalls[0] && !!applyCalls[0].body.batch_id);

  check('进度已到 100%', vm.rnProgressPct === 100, String(vm.rnProgressPct));
  check('进度文案含成功/失败', vm.rnProgressText.includes('成功 1') && vm.rnProgressText.includes('失败 1'),
    vm.rnProgressText);
  check('结果文案提示重试', vm.rnMsg.includes('失败 1 条'), vm.rnMsg);

  const c1 = vm.rnRows.find(r => r.campaign_id === 'c1');
  check('成功的行就地变成「无变化」', c1.unchanged === true && c1.selectable === false, JSON.stringify(c1));
  check('成功的行原名已更新', c1.old_name === '01_aaa_甲_高客单_20261201', c1.old_name);
  check('失败的行保持原样', vm.rnRows.find(r => r.campaign_id === 'c2').unchanged === false);

  const retryBtn = [...window.document.querySelectorAll('button')]
    .find(b => b.textContent.includes('重试失败'));
  check('出现「重试失败」按钮', !!retryBtn, retryBtn ? retryBtn.textContent.trim() : '');

  console.log('\n[5] 重试失败项');
  calls.length = 0;
  await vm.rnRetryFailed();
  await sleep(150);
  const retryCalls = calls.filter(c => c.url.includes('/apply'));
  check('重试发了一次请求', retryCalls.length === 1, String(retryCalls.length));
  const retryItems = (retryCalls[0] && retryCalls[0].body.items) || [];
  check('只重试失败的那条', retryItems.length === 1 && retryItems[0].campaign_id === 'c2',
    JSON.stringify(retryItems.map(i => i.campaign_id)));
  check('重试复用新名字', retryItems[0] && retryItems[0].new_name === '02_bbb_乙_高客单_20261120');
  check('重试后无失败项', vm.rnFailed.length === 0, JSON.stringify(vm.rnFailed));
  check('重试后按钮消失', ![...window.document.querySelectorAll('button')]
    .some(b => b.textContent.includes('重试失败')));

  console.log('\n[6] 筛选条件变化会清空预览');
  vm.rnIncludePaused = true;
  vm.rnReset();
  await sleep(60);
  check('切状态后预览清空', vm.rnRows.length === 0, String(vm.rnRows.length));

  console.log('\n' + '='.repeat(78));
  console.log(`结果：PASS ${OK}  FAIL ${FAIL}`);
  console.log('='.repeat(78));
  process.exit(FAIL === 0 ? 0 : 1);
})();
