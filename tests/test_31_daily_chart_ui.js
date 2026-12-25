/**
 * v2.34 前端验收：店铺日报「趋势图」（勾指标 / 勾店铺 / 选时间 / 导出 PNG）。
 *
 * 用真实 Vue 3 运行时在 jsdom 里跑 static/index.html，只打桩 fetch：
 *   1. 切到店铺日报页自动初始化趋势图：默认时间 = 当月 1 号 ~ 昨天，默认勾点击 + 会话
 *   2. 默认店铺 = 点击最高的 6 家；店铺按展示名 A→Z 排序、颜色固定跟随店铺
 *   3. 指标勾选 / 店铺勾选 / 全选 / 清空 都会改状态且指标面板按固定顺序排
 *   4. 时间快捷按钮（近 7 天 / 近 14 天 / 近 30 天 / 当前月份）与跨月取数
 *   5. 业务报告未到的天（pending）按缺数处理，不画成 0
 *   6. 导出按钮：无 canvas 环境给友好提示，不抛错；页面结构（画布 / 日期 / 按钮）齐全
 *
 * 运行：node tests/test_31_daily_chart_ui.js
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
function json(obj, ok = true) {
  return { ok, status: ok ? 200 : 500, json: async () => obj };
}

const pad2 = (n) => String(n).padStart(2, '0');
const isoOf = (dt) => `${dt.getFullYear()}-${pad2(dt.getMonth() + 1)}-${pad2(dt.getDate())}`;
const today = new Date();
const TODAY = isoOf(today);
const YESTERDAY = isoOf(new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1));
const THIS_MONTH = TODAY.slice(0, 7);

const SHOPS = [
  { shop_id: 's1', shop_name: '测试店一' },
  { shop_id: 's2', shop_name: '测试店二' },
  { shop_id: 's3', shop_name: '测试店三' },
  { shop_id: 's4', shop_name: '测试店四' },
  { shop_id: 's5', shop_name: '测试店五' },
  { shop_id: 's6', shop_name: '测试店六' },
  { shop_id: 's7', shop_name: '测试店七' },
  { shop_id: 's8', shop_name: '测试店八' },
];

// 每个月的表格：1~24 号有数据；s1 在 23 号是「业务报告未到」（pending）
function monthTable(month) {
  const [y, mo] = month.split('-').map(Number);
  const last = new Date(y, mo, 0).getDate();
  const days = [];
  for (let d = 1; d <= last; d++) days.push(`${month}-${pad2(d)}`);
  const maxDay = Math.min(24, last);
  const shops = SHOPS.map((s, idx) => {
    const i = idx + 1;   // 1..8，数字越大点击越高
    const cells = {};
    for (let d = 1; d <= maxDay; d++) {
      const day = `${month}-${pad2(d)}`;
      cells[day] = {
        clicks: 10 * i + d, sessions: 100 * i + d, cost: i * 1.5, pv: 200 + i,
        ratio: 0.9, cost_per_session: 1.2, pending: false,
      };
    }
    if (s.shop_id === 's1' && maxDay >= 23) {
      cells[`${month}-23`] = { clicks: 30, sessions: 0, cost: 2, pv: 0, ratio: null, cost_per_session: null, pending: true };
    }
    return { shop_id: s.shop_id, shop_name: s.shop_name, display_name: s.shop_name, cells };
  });
  return { ok: true, month, days, shops, summary: { shops: shops.length, days: days.length, cells: 1, pending_days: [], last_sync: '' } };
}

function makeFetch() {
  return async (url, opts) => {
    const u = String(url);
    const method = ((opts && opts.method) || 'GET').toUpperCase();
    calls.push({ url: u, method });
    if (u === '/api/shops') return json({ shops: SHOPS });
    if (u.startsWith('/api/shop-daily/table')) {
      const m = /month=([\d-]+)/.exec(u);
      return json(monthTable(m ? m[1] : THIS_MONTH));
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
    // jsdom 没装 canvas：getContext 一律返回 null，验证导出走友好提示而不是抛错
    win.HTMLCanvasElement.prototype.getContext = () => null;
  },
});
const { window } = dom;
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const q = (sel) => window.document.querySelector(sel);
const qa = (sel) => [...window.document.querySelectorAll(sel)];

(async () => {
  console.log('='.repeat(78));
  console.log('v2.34 前端验收：店铺日报「趋势图」（勾指标 / 勾店铺 / 选时间 / 导出 PNG）');
  console.log('='.repeat(78));
  const vm = window.__vm;
  if (!vm) { console.log('  [FAIL] 未能获取 Vue 组件实例'); process.exit(1); }
  await sleep(150);

  console.log('\n[1] 结构：卡片 / 6 个指标 / 日期 / 店铺 / 导出按钮');
  const sec = q('#daily-chart');
  check('店铺日报页下方有趋势图卡片', !!sec);
  const secText = sec ? sec.textContent : '';
  check('6 个指标可勾选',
        ['广告点击', '会话', '广告花费', '浏览量', '自然流比例', '每次会话成本'].every(t => secText.includes(t))
        && !secText.includes('点击÷会话') && !secText.includes('花费÷会话')
        && qa('#daily-chart input[type=checkbox][value]').length === 6,
        String(qa('#daily-chart input[type=checkbox][value]').length));
  check('有开始 / 结束日期输入', !!q('#dc-start') && !!q('#dc-end')
        && q('#dc-start').getAttribute('type') === 'date' && q('#dc-end').getAttribute('type') === 'date');
  check('有 4 个时间快捷按钮', ['近 7 天', '近 14 天', '近 30 天', '当前月份'].every(t => secText.includes(t)));
  check('有「导出 PNG 图片」按钮', !!q('#daily-chart-export') && secText.includes('导出 PNG 图片'));
  check('有画布', !!q('#daily-chart-canvas'));
  check('有 3 种看图方式（分店分开 / 叠加对比 / 归一化）',
        ['分店分开', '叠加对比', '归一化'].every(t => secText.includes(t))
        && qa('#dc-mode button').length === 3,
        String(qa('#dc-mode button').length));
  check('默认看图方式 = 分店分开（避免多家店叠在一起看不出差别）', vm.dcMode === 'split', vm.dcMode);

  console.log('\n[2] 切到店铺日报 → 自动初始化趋势图');
  calls.length = 0;
  await vm.switchTab('daily');
  await sleep(250);
  check('切页后拉取当月日报表', calls.some(c => c.url.startsWith('/api/shop-daily/table') && c.url.includes('month=' + THIS_MONTH)),
        JSON.stringify(calls.map(c => c.url).slice(0, 4)));
  check('默认时间 = 当月 1 号 ~ 昨天（当天数据没同步完整不画）',
        vm.dcStart === `${THIS_MONTH}-01` && vm.dcEnd === YESTERDAY, `${vm.dcStart} ~ ${vm.dcEnd}`);
  check('默认勾选「广告点击 + 会话」', JSON.stringify(vm.dcMetrics) === JSON.stringify(['clicks', 'sessions']), JSON.stringify(vm.dcMetrics));
  check('加载到 8 家店铺（展示名齐全）', vm.dcShops.length === 8
        && SHOPS.every(x => vm.dcShops.some(s => s.shop_id === x.shop_id && s.display_name === x.shop_name)));
  check('默认勾选点击最高的 6 家（s3~s8，不选最低的 s1/s2）',
        vm.dcShopIds.length === 6 && !vm.dcShopIds.includes('s1') && !vm.dcShopIds.includes('s2')
        && vm.dcShopIds.includes('s8'), JSON.stringify(vm.dcShopIds));
  check('日期裁剪掉首尾没数据的天', vm.dcDays.length >= 1 && vm.dcDays[vm.dcDays.length - 1] <= YESTERDAY,
        `${vm.dcDays[0]} ~ ${vm.dcDays[vm.dcDays.length - 1]}（${vm.dcDays.length} 天）`);
  check('店铺颜色固定跟随店铺（s1 与 s2 颜色不同）', vm.dcShopColor('s1') !== vm.dcShopColor('s2')
        && vm.dcShopColor('s1').startsWith('#'), vm.dcShopColor('s1') + ' / ' + vm.dcShopColor('s2'));
  const s1 = vm.dcShops.find(s => s.shop_id === 's1');
  check('业务报告未到（pending）的会话按缺数处理，不画成 0',
        vm.dcCellValue(s1, `${THIS_MONTH}-23`, 'sessions') === null
        && vm.dcCellValue(s1, `${THIS_MONTH}-23`, 'clicks') === 30,
        String(vm.dcCellValue(s1, `${THIS_MONTH}-23`, 'sessions')));

  console.log('\n[3] 指标勾选 / 店铺勾选');
  vm.dcToggleMetric('cost');
  await sleep(60);
  check('勾上「广告花费」→ 面板按定义顺序排（点击 / 会话 / 花费）',
        JSON.stringify(vm.dcMetrics) === JSON.stringify(['clicks', 'sessions', 'cost']), JSON.stringify(vm.dcMetrics));
  vm.dcToggleMetric('clicks');
  await sleep(60);
  check('取消「广告点击」', JSON.stringify(vm.dcMetrics) === JSON.stringify(['sessions', 'cost']), JSON.stringify(vm.dcMetrics));
  vm.dcToggleMetric('clicks');
  await sleep(60);
  vm.dcToggleShop('s8');
  await sleep(60);
  check('取消 1 家店铺 → 剩 5 家', vm.dcShopIds.length === 5 && !vm.dcShopIds.includes('s8'));
  vm.dcSelectAllShops();
  await sleep(60);
  check('全选 → 8 家', vm.dcShopIds.length === 8);
  vm.dcClearShops();
  await sleep(60);
  check('清空 → 0 家', vm.dcShopIds.length === 0);
  vm.dcToggleShop('s1');
  await sleep(60);
  check('再勾 1 家 → 1 家', JSON.stringify(vm.dcShopIds) === JSON.stringify(['s1']));
  // 点页面上的店铺勾选框（真实 DOM 事件）
  const shopBoxes = qa('#daily-chart input[type=checkbox]').filter(el => !el.getAttribute('value'));
  check('页面渲染了 8 个店铺勾选框', shopBoxes.length === 8, String(shopBoxes.length));
  shopBoxes[1].checked = true;
  shopBoxes[1].dispatchEvent(new window.Event('change'));
  await sleep(60);
  check('在页面上勾店铺生效', vm.dcShopIds.length === 2 && vm.dcShopIds.includes('s2'), JSON.stringify(vm.dcShopIds));
  // 点页面上的指标勾选框
  const metricBoxes = qa('#daily-chart input[type=checkbox][value]');
  metricBoxes[3].checked = true;   // 浏览量
  metricBoxes[3].dispatchEvent(new window.Event('change'));
  await sleep(60);
  check('在页面上勾指标生效', vm.dcMetrics.includes('pv'), JSON.stringify(vm.dcMetrics));

  console.log('\n[3b] 看图方式：分店分开 / 叠加对比 / 归一化（用假 ctx 跑真实渲染函数）');
  const fakeCtx = () => {
    const c = { textBaseline: '', textAlign: '', fillStyle: '', strokeStyle: '', font: '', lineWidth: 1, lineJoin: '', lineCap: '' };
    for (const fn of ['fillText', 'beginPath', 'arc', 'fill', 'moveTo', 'lineTo', 'stroke']) c[fn] = () => {};
    c.measureText = (t) => ({ width: String(t).length * 7 });
    return c;
  };
  const TH = { bg: '#fff', title: '#000', sub: '#666', axis: '#999', grid: '#eee' };
  vm.dcShopIds = ['s3', 's4', 's5'];
  await sleep(80);
  const baseOpt = {
    days: vm.dcDays, shops: vm.dcShops, selectedShopIds: vm.dcShopIds, theme: TH,
    title: '店铺日报趋势', rangeText: 'r', exportMode: false,
  };
  const Lsplit = vm.dcRender(fakeCtx(), 900, { ...baseOpt, metrics: ['clicks', 'sessions'], mode: 'split' });
  check('分店分开：每个指标 × 每家店各一张小图（2 指标 × 3 店 = 6 张）',
        Lsplit.panels.length === 6 && Lsplit.panels.every(p => p.shopIds.length === 1),
        String(Lsplit.panels.length));
  check('分店分开：每张图各自纵轴（两列排布：前两张同一行、第三张换行）',
        Lsplit.panels[0].x1 - Lsplit.panels[0].x0 < 460
        && Lsplit.panels[0].oy === Lsplit.panels[1].oy && Lsplit.panels[2].oy > Lsplit.panels[0].oy,
        JSON.stringify({ w: Math.round(Lsplit.panels[0].x1 - Lsplit.panels[0].x0), oy0: Lsplit.panels[0].oy, oy1: Lsplit.panels[1].oy }));
  // 悬停命中：两列并排时，右列小图必须命中右列自己的面板（之前只看 y，永远命中左列 → 右列悬停没反应）
  const pL = Lsplit.panels[0], pR = Lsplit.panels[1];
  const yMid = pL.oy + Math.floor(pL.panelH / 2);
  const xL = Math.round((pL.x0 + pL.x1) / 2), xR = Math.round((pR.x0 + pR.x1) / 2);
  const hitL = vm.dcHitPanel(Lsplit, xL, yMid), hitR = vm.dcHitPanel(Lsplit, xR, yMid);
  check('左列悬停命中左列小图', hitL === pL && hitL.shopIds[0] === 's3', JSON.stringify(hitL && hitL.shopIds));
  check('右列悬停命中右列小图（修复前命中不到）', hitR === pR && hitR.shopIds[0] === 's4', JSON.stringify(hitR && hitR.shopIds));
  check('两列之间的缝隙不命中任何小图', vm.dcHitPanel(Lsplit, Math.round((pL.cx1 + pR.cx0) / 2), yMid) === null);
  const Lov = vm.dcRender(fakeCtx(), 900, { ...baseOpt, metrics: ['clicks', 'sessions'], mode: 'overlay' });
  check('叠加对比：每个指标一张图，3 家店画在同一张里',
        Lov.panels.length === 2 && Lov.panels.every(p => p.shopIds.length === 3),
        String(Lov.panels.length));
  const maxClicks = Math.max(...vm.dcShops.filter(s => vm.dcShopIds.includes(s.shop_id))
    .flatMap(s => vm.dcDays.map(d => vm.dcCellValue(s, d, 'clicks'))).filter(v => v !== null));
  check('叠加对比：从 0 起，最大刻度 = 实际最大读数（不往上凑整）',
        Lov.panels[0].axis.lo === 0 && Lov.panels[0].axis.hi === maxClicks,
        JSON.stringify(Lov.panels[0].axis) + ' max=' + maxClicks);
  const s3 = vm.dcShops.find(s => s.shop_id === 's3');
  const s3clicks = vm.dcDays.map(d => vm.dcCellValue(s3, d, 'clicks')).filter(v => v !== null);
  check('分店分开：纵轴贴着实际波动范围（最小 = 实际最小读数、最大 = 实际最大读数，波折更大）',
        Lsplit.panels[0].axis && Lsplit.panels[0].axis.lo === Math.min(...s3clicks)
        && Lsplit.panels[0].axis.hi === Math.max(...s3clicks) && Lsplit.panels[0].axis.lo > 0,
        JSON.stringify(Lsplit.panels[0].axis) + ' vs ' + JSON.stringify([Math.min(...s3clicks), Math.max(...s3clicks)]));
  const Lratio = vm.dcRender(fakeCtx(), 900, { ...baseOpt, metrics: ['ratio'], mode: 'split' });
  check('自然流比例不再用 0~1 整段刻度（到不了 1.0，标尺收紧到数据附近）',
        Lratio.panels[0].axis.lo >= 0.5 && Lratio.panels[0].axis.hi <= 1.0
        && Lratio.panels[0].axis.hi - Lratio.panels[0].axis.lo < 0.6,
        JSON.stringify(Lratio.panels[0].axis));
  const LratioOv = vm.dcRender(fakeCtx(), 900, { ...baseOpt, metrics: ['ratio'], mode: 'overlay' });
  check('叠加模式的自然流比例：从 0 起，最大刻度 = 实际最大读数（不再是 1.0）',
        LratioOv.panels[0].axis.lo === 0 && LratioOv.panels[0].axis.hi === 0.9,
        JSON.stringify(LratioOv.panels[0].axis));
  const Lnorm = vm.dcRender(fakeCtx(), 900, { ...baseOpt, metrics: ['clicks'], mode: 'norm' });
  check('归一化：每店按区间均值 = 100 折算（均值已算出）',
        Lnorm.panels.length === 1 && Lnorm.panels[0].norm === true
        && ['s3', 's4', 's5'].every(id => Lnorm.panels[0].means[id] > 0),
        JSON.stringify(Lnorm.panels[0].means));
  // 点击页面上的模式按钮
  qa('#dc-mode button')[1].click();
  await sleep(80);
  check('点「叠加对比」切到 overlay', vm.dcMode === 'overlay', vm.dcMode);
  qa('#dc-mode button')[2].click();
  await sleep(80);
  check('点「归一化」切到 norm', vm.dcMode === 'norm', vm.dcMode);
  qa('#dc-mode button')[0].click();
  await sleep(80);
  check('点回「分店分开」', vm.dcMode === 'split', vm.dcMode);

  console.log('\n[4] 时间切换（近 7 天 / 当前月份 / 跨月）');
  calls.length = 0;
  await vm.dcQuick(7);
  await sleep(120);
  const d7 = (n) => isoOf(new Date(today.getFullYear(), today.getMonth(), today.getDate() - n));
  check('近 7 天 = 7 天前 ~ 昨天', vm.dcStart === d7(7) && vm.dcEnd === d7(1), `${vm.dcStart} ~ ${vm.dcEnd}`);
  check('已拉过的月份走本地缓存，不重复打接口',
        calls.filter(c => c.url.startsWith('/api/shop-daily/table')).length === 0,
        JSON.stringify(calls.map(c => c.url)));
  await vm.dcQuick(0);
  await sleep(120);
  check('「当前月份」回到 1 号 ~ 昨天', vm.dcStart === `${THIS_MONTH}-01` && vm.dcEnd === YESTERDAY,
        `${vm.dcStart} ~ ${vm.dcEnd}`);
  // 跨月范围：上个月 20 号 ~ 本月 3 号
  const prev = new Date(today.getFullYear(), today.getMonth() - 1, 20);
  const prevMonth = isoOf(prev).slice(0, 7);
  vm.dcStart = isoOf(prev);
  vm.dcEnd = `${THIS_MONTH}-03`;
  calls.length = 0;
  await vm.dcLoad();
  await sleep(150);
  const monthCalls = calls.filter(c => c.url.startsWith('/api/shop-daily/table')).map(c => c.url);
  check('跨月范围补拉没缓存的那个月，已缓存的月份不重复拉',
        monthCalls.some(u => u.includes(prevMonth)) && !monthCalls.some(u => u.includes(THIS_MONTH)),
        JSON.stringify(monthCalls));
  check('跨月后日期连续、数据合并', vm.dcDays.includes(isoOf(prev)) && vm.dcDays.includes(`${THIS_MONTH}-03`)
        && vm.dcShops.length === 8, `${vm.dcDays[0]} ~ ${vm.dcDays[vm.dcDays.length - 1]}`);

  console.log('\n[5] 导出 PNG（无 canvas 环境友好提示，不抛错）');
  vm.toast = '';
  vm.dcExport();
  await sleep(60);
  check('无 canvas 环境给提示不抛错', String(vm.toast).includes('不支持'), String(vm.toast));
  vm.dcClearShops();
  await sleep(60);
  vm.toast = '';
  vm.dcExport();
  await sleep(60);
  check('没勾店铺时提示先勾选', String(vm.toast).includes('先勾选'), String(vm.toast));
  vm.dcSelectAllShops();
  await sleep(60);

  console.log('\n[6] 只读红线');
  const tbJs = html.slice(html.indexOf('/* ============ v2.34 店铺日报趋势图'), html.indexOf('/* ============ Tab 切换 ============ */'));
  check('趋势图代码只读：不含写广告 / 同步接口',
        !tbJs.includes('/api/shop-daily/sync') && !tbJs.includes('/api/ad-copy') && !tbJs.includes('/api/ads/')
        && !tbJs.includes('/api/auto/') && !tbJs.includes('/api/manual/'));
  check('趋势图只拉只读表格接口', tbJs.includes('/api/shop-daily/table'));

  console.log('\n' + '='.repeat(78));
  console.log(`结果：PASS ${OK}  FAIL ${FAIL}`);
  console.log('='.repeat(78));
  process.exit(FAIL ? 1 : 0);
})().catch((e) => {
  console.error('测试异常：', e);
  process.exit(1);
});
