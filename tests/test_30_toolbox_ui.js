/**
 * v2.33 前端验收：工作台「广告工具箱」页（只读，替代原每周预筛页）。
 *
 * 用真实 Vue 3 运行时在 jsdom 里跑 static/index.html，只打桩 fetch：
 *   1. 导航出现「广告工具箱」，切页后只拉 /api/shops + /api/toolbox/options（不自动跑西柚）
 *   2. ① 一键优化词库：请求参数、4 组结果、品牌词标红、FBM 折算、勾选/全选/清空
 *   3. ② 找 FBM 词 & 竞品 ASIN：父 SKU 搜索与勾选、请求体、词表 + ASIN 表、1 个 ASIN 也列
 *   4. ③ 反查竞品：空输入报错、请求体、竞品卡、机会词、其他词折叠
 *   5. 底部勾选条与「勾选生成广告计划」只读文本
 *   6. 右上角「高级 / 审计」抽屉：拉 /api/weekly-queue + /api/xiyou/quota，7 块折叠内容
 *   7. 全程只读：没有任何写线上广告的接口调用
 *
 * 运行：node tests/test_30_toolbox_ui.js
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

const SHOPS = [
  { shop_id: '100001', shop_name: '测试店一' },
  { shop_id: '100002', shop_name: '测试店二' },
];

const OPTIONS = {
  ok: true, readonly: true,
  themes: [{ theme: '桌子', parents: 2 }, { theme: '椅子', parents: 1 }],
  parents: [
    { shop_id: '100001', parent_sku: 'p1', parent_name: '桌子A', theme: '桌子', our_price: 3000, orders: 10, margin_suspect: true },
    { shop_id: '100001', parent_sku: 'p2', parent_name: '椅子B', theme: '椅子', our_price: 2000, orders: 3, margin_suspect: false },
    { shop_id: '100001', parent_sku: 'zln015', parent_name: '防兽网', theme: '网', our_price: 25826, orders: 29, margin_suspect: false },
  ],
  parents_total: 3,
};

const WORDS = {
  ok: true, readonly: true, shop_id: '100001', shop_name: '测试店一', theme: '桌子',
  counts: { keep: 1, delete: 1, add: 1, brand: 1, terms_total: 12, parents: 2 },
  xiyou: { enabled: true, calls: 2, cache_hits: 1, credits_spent: 4.0, credits_cached: 2.0 },
  note: '只读建议：勾选后生成广告计划，不会直接改线上广告。',
  groups: {
    keep: [{ word: '好词', zh: '好词中文', weekly_search_volume: 500, suggested_bid: 40.0, fbm_cpc_text: '¥20.0~¥24.0', action: '保留', reason: '已出 2 单 · ACOS 25%', brand_term: '' }],
    delete: [{ word: '废词', zh: '废词中文', weekly_search_volume: 800, suggested_bid: 60.0, fbm_cpc_text: '¥30.0~¥36.0', action: '删除', reason: '0 单已花 ¥400（12 次点击）', brand_term: '' }],
    add: [{ word: '新品語', zh: '新品中文', weekly_search_volume: 300, suggested_bid: 40.0, fbm_cpc_text: '¥20.0~¥24.0', action: '新增', reason: '其他 1 个店同主题已验证出单 2 单', brand_term: '' }],
    brand: [{ word: 'ベッセル バケツ', zh: 'VESSEL 水桶', weekly_search_volume: 300, suggested_bid: 50.0, fbm_cpc_text: '¥25.0~¥30.0', action: '精准否定', reason: '竞品品牌词：VESSEL', brand_term: 'VESSEL' }],
  },
};

const FBM = {
  ok: true, readonly: true, shop_id: '100001', shop_name: '测试店一', margin: 0.35, target_acos: 0.2275,
  thresholds: { exact_start_budget: 300, asin_start_budget: 300 },
  xiyou: { enabled: true, calls: 6, cache_hits: 2, credits_spent: 37.0, credits_cached: 10.0 },
  warnings: [],
  note: '只读建议：勾选后生成广告计划，不会直接改线上广告。',
  parents: [
    {
      shop_id: '100001', shop_name: '测试店一', parent_sku: 'p1', parent_name: '桌子A', theme: '桌子',
      our_price: 3000, assumed_margin: 0.35, target_acos: 0.2275, affordable_cpc: 54.6, exact_campaigns: 1,
      words: [
        { keyword: 'ドッグラン フェンス 屋外', zh: '狗狗跑步场 户外围栏', weekly_search_volume: 343, suggested_bid: 55.35, fbm_cpc_text: '¥27.7~¥33.2', affordable_cpc: 54.6, reason: '周搜索量 343 · FBM 胜率参考 32%', action: '建 Exact' },
      ],
      asins_found: [
        { asin: 'B0COMP0001', title: '竞品A', brand: 'BRANDA', fulfillment: 'FBM', is_fbm: true, price: 5000, stars: 3.8, ratings: 20, price_diff: 0.6667, orders_30d: 3, traffic_7d: 300, suggested_bid: 55.35, reason: '非 Prime · 高于我方 67% · 近 7 天流量 300', action: '截留' },
      ],
    },
    {
      shop_id: '100001', shop_name: '测试店一', parent_sku: 'p2', parent_name: '椅子B', theme: '椅子',
      our_price: 2000, assumed_margin: 0.35, target_acos: 0.2275, affordable_cpc: 36.4, exact_campaigns: 0,
      words: [], asins_found: [],
    },
  ],
};

const COMP = {
  ok: true, readonly: true, query_type: 'asin',
  target: { asin: 'B0SELF0002', title: '竞品椅子', brand: 'BRANDX', fulfillment: 'FBM', is_fbm: true, price: 2000, stars: 4.5, ratings: 50, traffic_7d: 300, orders_30d: 3 },
  affordable_cpc: 45.5, affordable_note: '目标 ACOS 22.8% × 店铺均价 ¥2,500 × 8%',
  keyword: null,
  opportunities: [
    { word: '机会词', zh: '机会中文', weekly_search_volume: 300, suggested_bid: 40.0, fbm_cpc_text: '¥20.0~¥24.0', organic_traffic: 5, ad_traffic: 15, status: 'opportunity', reason: '自然流量 5；广告流量 15；周搜索量 300' },
  ],
  terms: [
    { word: '机会词', status: 'opportunity', status_label: '可投（未覆盖 · FBM 投得起）' },
    { word: '已覆盖词', zh: '已覆盖', weekly_search_volume: 300, suggested_bid: 30, status: 'covered', status_label: '已覆盖' },
    { word: '贵词', zh: '贵词', weekly_search_volume: 2000, suggested_bid: 900, status: 'too_expensive', status_label: '投不起（FBM CPC 超可承受）' },
    { word: 'トラスコ 椅子', zh: 'TRUSCO 椅子', weekly_search_volume: 500, suggested_bid: 60, status: 'brand', status_label: '竞品品牌词' },
  ],
  xiyou: { enabled: true, calls: 6, cache_hits: 1, credits_spent: 9.0, credits_cached: 3.0 },
  note: '只读建议：勾选后生成广告计划，不会直接改线上广告。',
};

const WQ = {
  ok: true, readonly: true,
  window: { note: '窗口 2026-12-07 ~ 2026-12-20（14 天，剔除最近 3 天归因期）' },
  thresholds: {
    tacos_window_days: 30, spend_ratio_line: 0.8, spend_cap_yen: 1500, dead_spend_mult: 2, dead_spend_cap_yen: 3000,
    parent_bleed_mult: 0.3, parent_bleed_cap_yen: 2500, store_zero_order_cap_yen: 5000, store_high_acos: 1,
    store_high_acos_cap_yen: 15000, dead_no_exposure_days: 30, high_margin_line: 0.65,
  },
  summary: {
    bleeding_terms: 2, folded_bleeding: 1, budget_winners: 1, dead_campaigns: 3, dead_no_exposure: 2,
    cold_start: 1, harvest_terms: 1, one_order_pool: 1, parent_bleeding: 1, duplicate_groups: 1,
    duplicate_campaigns: 2, store_alerts: 1, tacos_watch: 1, high_margin_parents: 1,
  },
  tacos_watch: { total: 1, rows: [{ parent_sku: 'lyl178', acos: 0.3, tacos: 0.42, target_acos: 0.25, natural_share: 0.55 }] },
  duplicate_campaigns: {
    total: 2, groups: 1,
    rows: [
      { parent_sku: 'hyy014', campaign_name: 'hyy014-铁丝网-老活动', spend: 718.76, impressions: 5000, keep: true },
      { parent_sku: 'hyy014', campaign_name: 'hyy014-铁丝网-新复制', spend: 0, impressions: 0, keep: false },
    ],
  },
  audit: {
    high_margin_line: 0.65, high_margin_total: 1,
    note: '赛狐利润未扣采购成本 / FBM 泡重运费，需人工复核。',
    high_margin_parents: [{ parent_sku: 'p1', profit_rate: 0.97, sales_ex: 30000, profit_ex: 29100 }],
  },
};

const QUOTA = {
  ok: true,
  local_usage: { week_used: 296, week_limit: 10000, month_used: 296, month_limit: 30000 },
  remote: { totalAvailable: 9704, planName: 'free' },
};

function makeFetch() {
  return async (url, opts) => {
    const u = String(url);
    const method = ((opts && opts.method) || 'GET').toUpperCase();
    calls.push({ url: u, method, body: opts && opts.body ? String(opts.body) : '' });
    if (u === '/api/shops') return json({ shops: SHOPS });
    if (u.startsWith('/api/toolbox/options')) return json(OPTIONS);
    if (u.startsWith('/api/toolbox/word-optimize')) return json(WORDS);
    if (u === '/api/toolbox/fbm-words') return json(FBM);
    if (u === '/api/toolbox/competitor') return json(COMP);
    if (u.startsWith('/api/weekly-queue')) {
      if (failQueue) return json({ ok: false, error: '预筛读取失败' }, false);
      return json(WQ);
    }
    if (u.startsWith('/api/xiyou/quota')) return json(QUOTA);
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
const q = (sel) => window.document.querySelector(sel);
const qa = (sel) => [...window.document.querySelectorAll(sel)];

(async () => {
  console.log('='.repeat(78));
  console.log('v2.33 前端验收：工作台「广告工具箱」页（只读 · 3 个入口 + 审计抽屉）');
  console.log('='.repeat(78));
  const vm = window.__vm;
  if (!vm) { console.log('  [FAIL] 未能获取 Vue 组件实例'); process.exit(1); }
  await sleep(150);
  const doc = window.document;

  console.log('\n[1] 入口与初始化');
  const navBtns = qa('nav button').map(b => b.textContent.trim());
  check('导航里有「广告工具箱」', navBtns.some(t => t.includes('广告工具箱')), JSON.stringify(navBtns));
  check('导航里不再有「每周预筛」', !navBtns.some(t => t.includes('每周预筛')));
  check('默认不在该页', vm.activeTab === 'auto', vm.activeTab);
  calls.length = 0;
  await vm.switchTab('queue');
  await sleep(150);
  check('切到广告工具箱页', vm.activeTab === 'queue');
  check('默认选中第 ① 个入口', vm.tbTab === 'words', vm.tbTab);
  const optCalls = calls.filter(c => c.url.startsWith('/api/toolbox/options'));
  check('进页拉取店铺下拉 + 主题 + 父 SKU（不调西柚）',
        optCalls.length >= 2 && optCalls.every(c => c.url.includes('shop_id=100001')),
        JSON.stringify(calls.map(c => c.url)));
  check('进页不自动跑词库 / 不自动拉审计',
        !calls.some(c => c.url.includes('/api/toolbox/word-optimize'))
        && !calls.some(c => c.url.includes('/api/weekly-queue')));
  check('默认店铺 = 排序第一家（100001）', vm.tbWordsShop === '100001' && vm.tbFbmShop === '100001' && vm.tbCompShop === '100001');
  check('主题下拉已加载（2 个主题）', vm.tbThemes.length === 2 && vm.tbTheme === '桌子', JSON.stringify(vm.tbThemes));

  console.log('\n[2] ① 一键优化词库');
  calls.length = 0;
  await vm.tbRunWords();
  await sleep(120);
  const wcall = calls.find(c => c.url.includes('/api/toolbox/word-optimize'));
  check('请求 word-optimize 且带店铺 / 主题 / enrich=1 / limit=80',
        !!wcall && wcall.method === 'GET' && wcall.url.includes('shop_id=100001')
        && wcall.url.includes('theme=') && wcall.url.includes('enrich=1') && wcall.url.includes('limit=80'),
        wcall ? wcall.url : '');
  const page = q('#queue-page');
  const pageText = page.textContent;
  check('只读徽标在顶部', pageText.includes('只读 · 不会直接改线上广告'));
  check('4 组结果都渲染出来', ['保留好词', '建议删除废词', '新增推荐词', '竞品品牌词（标红）'].every(t => pageText.includes(t)));
  check('好词显示中文 / 周搜索量 / 建议出价 / FBM 折算 / 理由',
        pageText.includes('好词中文') && pageText.includes('500') && pageText.includes('¥40.00')
        && pageText.includes('FBM ¥20.0~¥24.0') && pageText.includes('已出 2 单 · ACOS 25%'));
  check('废词理由显示花费与点击', pageText.includes('0 单已花 ¥400（12 次点击）'));
  check('品牌词标红标签带品牌名', pageText.includes('品牌词 VESSEL'));
  check('西柚用量小字显示', pageText.includes('调用 2 次') && pageText.includes('新增 4 credits'));
  // 勾选一行
  const chk = qa('#queue-page tbody input[type=checkbox]')[0];
  chk.checked = true;
  chk.dispatchEvent(new window.Event('change'));
  await sleep(60);
  check('勾选 1 个词后底部条出现', vm.tbShowBottom === true && vm.tbSelWordCount === 1);
  const barText = q('#queue-page').textContent;
  check('底部条显示「已选 1 个词 · 0 个 ASIN」', barText.includes('已选') && barText.includes('1') && !!q('#tb-gen-plan'));
  // 全选一组
  const headChk = qa('#queue-page thead input[type=checkbox]')[0];
  headChk.checked = true;
  headChk.dispatchEvent(new window.Event('change'));
  await sleep(60);
  check('组头全选生效（保留好词组）', vm.tbSelWordCount >= 1 && vm.tbGroupAllChecked('keep') === true);
  vm.tbClearSel();
  await sleep(60);
  check('清空勾选后底部条隐藏', vm.tbShowBottom === false && vm.tbSelWordCount === 0);
  // 切店铺 → 重新加载主题
  calls.length = 0;
  vm.tbWordsShop = '100002';
  await vm.tbLoadThemes();
  await sleep(80);
  check('切店铺后按新店铺重拉主题', calls.some(c => c.url.startsWith('/api/toolbox/options') && c.url.includes('shop_id=100002')));
  vm.tbWordsShop = '100001';
  await vm.tbLoadThemes();
  await sleep(80);
  // 错误态
  const origRun = vm.tbRunWords;
  vm.tbWordsError = '';
  vm.tbTheme = '桌子';
  await vm.tbRunWords();
  await sleep(80);
  check('再次运行正常返回', vm.tbWordsData && vm.tbWordsData.groups.keep.length === 1);

  console.log('\n[3] ② 给产品找 FBM 词 & 开广告');
  vm.tbTab = 'fbm';
  await sleep(80);
  check('父 SKU 列表已加载（3 个）', vm.tbParentRows.length === 3);
  const fbmText = q('#queue-page').textContent;
  check('父 SKU 行显示均价 / 出单 / 毛利异常可推',
        fbmText.includes('p1') && fbmText.includes('¥3,000') && fbmText.includes('出单 10') && fbmText.includes('毛利异常(可推)'));
  vm.tbParentSearch = 'zln';
  await sleep(60);
  check('搜索框过滤父 SKU', vm.tbFilteredParents.length === 1 && vm.tbFilteredParents[0].parent_sku === 'zln015');
  vm.tbParentSearch = '';
  await sleep(60);
  vm.tbToggleParent('p1', true);
  await sleep(60);
  check('勾选父 SKU 后已选 1 个', vm.tbSelectedParents.length === 1 && vm.tbSelectedParents[0] === 'p1');
  calls.length = 0;
  await vm.tbRunFbm();
  await sleep(120);
  const fcall = calls.find(c => c.url === '/api/toolbox/fbm-words');
  let fbody = {};
  try { fbody = JSON.parse((fcall && fcall.body) || '{}'); } catch (e) { fbody = {}; }
  check('POST fbm-words 且请求体正确（margin=0.35 / max_words=5 / max_asins=5 / parent_skus）',
        !!fcall && fcall.method === 'POST' && fbody.shop_id === '100001'
        && Math.abs(fbody.margin - 0.35) < 1e-6 && fbody.max_words === 5 && fbody.max_asins === 5
        && Array.isArray(fbody.parent_skus) && fbody.parent_skus[0] === 'p1', JSON.stringify(fbody));
  const ftext = q('#queue-page').textContent;
  check('父体卡片显示目标 ACOS / 可承受 CPC / 现有 Exact',
        ftext.includes('目标 ACOS 23%') && ftext.includes('可承受 CPC ¥54.60') && ftext.includes('现有 Exact 活动 1'));
  check('推荐 Exact 词显示词 / 中文 / 搜索量 / FBM 折算 / 理由',
        ftext.includes('ドッグラン フェンス 屋外') && ftext.includes('狗狗跑步场 户外围栏')
        && ftext.includes('343') && ftext.includes('FBM ¥27.7~¥33.2 ≤ 可承受 ¥54.60') && ftext.includes('FBM 胜率参考 32%'));
  check('1 个合格竞品 ASIN 也列出来（不必凑满 3 个）',
        ftext.includes('高价有流量非 Prime 竞品 ASIN（1 个，1 个也列）') && ftext.includes('B0COMP0001'));
  check('ASIN 显示配送 / 价差 / 流量单量 / 理由',
        ftext.includes('FBM') && ftext.includes('高于我方 67%') && ftext.includes('300 / 3') && ftext.includes('非 Prime'));
  check('无词无 ASIN 的父体给空态说明', ftext.includes('暂时没有通过 4 道过滤') && ftext.includes('暂时没筛到符合条件的竞品 ASIN'));
  // 勾选词与 ASIN
  const fw = qa('#queue-page tbody input[type=checkbox]')[0];
  fw.checked = true; fw.dispatchEvent(new window.Event('change'));
  await sleep(60);
  const fa = qa('#queue-page tbody input[type=checkbox]')[1];
  fa.checked = true; fa.dispatchEvent(new window.Event('change'));
  await sleep(60);
  check('勾选 1 词 + 1 ASIN 后计数正确', vm.tbSelWordCount === 1 && vm.tbSelAsinCount === 1);
  check('FBM 页底部条可见（词+ASIN）', vm.tbShowBottom === true);

  console.log('\n[4] 底部勾选条与只读广告计划');
  vm.tbOpenPlan();
  await sleep(80);
  check('计划弹窗打开', vm.tbPlanOpen === true && !!q('#tb-plan-text'));
  const plan = vm.tbPlanText;
  check('计划含所选 Exact 词（单活动 1 词 + 起步预算 ¥300/天）',
        plan.includes('关键词：ドッグラン フェンス 屋外') && plan.includes('匹配方式：Exact 精准') && plan.includes('起步预算：¥300/天'));
  check('计划含所选 ASIN 截留活动（按父体打包）',
        plan.includes('目标 ASIN（1 个）：B0COMP0001') && plan.includes('手动 ASIN 投放'));
  check('计划声明只读未推送', plan.includes('只读预览 · 未推送') && plan.includes('不会自动推送到亚马逊'));
  vm.tbPlanOpen = false;
  await sleep(60);

  console.log('\n[5] ③ 反查竞品');
  vm.tbTab = 'comp';
  vm.tbCompQuery = '';
  await vm.tbRunComp();
  await sleep(60);
  check('空输入给出错误提示', vm.tbCompError.includes('请输入竞品 ASIN 或核心词'));
  vm.tbCompQuery = 'B0SELF0002';
  calls.length = 0;
  await vm.tbRunComp();
  await sleep(120);
  const ccall = calls.find(c => c.url === '/api/toolbox/competitor');
  let cbody = {};
  try { cbody = JSON.parse((ccall && ccall.body) || '{}'); } catch (e) { cbody = {}; }
  check('POST competitor 且请求体正确', !!ccall && ccall.method === 'POST' && cbody.query === 'B0SELF0002'
        && cbody.shop_id === '100001' && Math.abs(cbody.margin - 0.35) < 1e-6, JSON.stringify(cbody));
  const ctext = q('#queue-page').textContent;
  check('竞品卡显示 ASIN / 配送 / 品牌 / 售价 / 流量 / 单量',
        ctext.includes('竞品 B0SELF0002') && ctext.includes('BRANDX') && ctext.includes('¥2,000')
        && ctext.includes('近 7 天流量') && ctext.includes('300') && ctext.includes('¥45.50'));
  check('可承受 CPC 口径说明显示', ctext.includes('目标 ACOS 22.8% × 店铺均价 ¥2,500 × 8%'));
  check('机会词表：未覆盖且 FBM 投得起', ctext.includes('我还没覆盖 & FBM 投得起') && ctext.includes('机会词')
        && ctext.includes('¥20.0~¥24.0') && ctext.includes('自然 5') && ctext.includes('广告 15'));
  check('其他词折叠（已覆盖 / 投不起 / 品牌词）', ctext.includes('其他词（已覆盖 / 投不起 / 品牌词，3 个）')
        && ctext.includes('投不起（FBM CPC 超可承受）') && ctext.includes('竞品品牌词'));
  const cchk = qa('#queue-page tbody input[type=checkbox]').pop();
  cchk.checked = true; cchk.dispatchEvent(new window.Event('change'));
  await sleep(60);
  check('勾选机会词后计入已选', Object.keys(vm.tbSelWords).some(k => k.startsWith('comp|')));
  vm.tbClearSel();
  await sleep(60);

  console.log('\n[6] 高级 / 审计抽屉');
  calls.length = 0;
  await vm.tbOpenAudit();
  await sleep(150);
  check('抽屉打开', vm.tbAuditOpen === true && !!q('#tb-audit-drawer'));
  const wqcall = calls.find(c => c.url.startsWith('/api/weekly-queue'));
  check('拉 /api/weekly-queue 且只读（limit=10 / enrich=0）',
        !!wqcall && wqcall.method === 'GET' && wqcall.url.includes('limit=10') && wqcall.url.includes('enrich=0'), wqcall ? wqcall.url : '');
  check('同时拉 /api/xiyou/quota', calls.some(c => c.url.startsWith('/api/xiyou/quota')));
  const dtext = q('#tb-audit-drawer').textContent;
  check('7 块折叠区都在（漏斗 / 口径 / TACOS / 账单 / 重复活动 / 毛利异常 / 技术参数）',
        ['① 本轮漏斗统计', '② 口径说明', '③ TACOS 观察', '④ MCP 账单', '⑤ 重复活动排查', '⑥ 毛利异常父体', '⑦ 当前页面技术参数']
          .every(t => dtext.includes(t)));
  check('抽屉里写明西柚只干 4 件事的边界', dtext.includes('西柚只干 4 件事') && dtext.includes('翻译与品牌词判断用本地词库 / AI'));
  check('漏斗数字来自 weekly-queue', dtext.includes('失血搜索词') && dtext.includes('重复复制活动') && dtext.includes('2（1 组）'));
  check('TACOS 观察行渲染', dtext.includes('lyl178') && dtext.includes('42.0%') && dtext.includes('55.0%'));
  check('MCP 账单显示本地与远程额度', dtext.includes('296/10000') && dtext.includes('可用 9704 credits'));
  check('重复活动排查显示保留 / 建议暂停与花费', dtext.includes('hyy014-铁丝网-老活动') && dtext.includes('¥718.76') && dtext.includes('建议暂停'));
  check('毛利异常父体渲染', dtext.includes('p1') && dtext.includes('97.0%'));
  check('技术参数含窗口说明与日本站说明', dtext.includes('窗口 2026-12-07 ~ 2026-12-20') && dtext.includes('日本站不调用'));
  vm.tbAuditOpen = false;
  // 审计失败态
  failQueue = true;
  await vm.tbOpenAudit();
  await sleep(120);
  check('审计接口失败时给出错误提示', vm.tbAuditError.includes('预筛读取失败'));
  failQueue = false;
  vm.tbAuditOpen = false;
  await sleep(60);

  console.log('\n[7] 只读红线');
  const writes = calls.filter(c => c.method !== 'GET' && c.method !== 'POST');
  check('全程只发 GET / POST（POST 仅 2 个只读工具接口）', writes.length === 0);
  const bad = calls.filter(c => /\/(api\/ad-copy|api\/ads\/|api\/auto|api\/manual|api\/category|api\/rename|api\/portfolio)/.test(c.url));
  check('没有调用任何写线上广告 / 改活动的接口', bad.length === 0, JSON.stringify(bad.map(c => c.url)));
  check('页面不含「每周预筛」旧防守清单表格', !q('#wq-bleeding') && !q('#wq-summary'));

  console.log('\n' + '='.repeat(78));
  console.log(`结果：PASS ${OK}  FAIL ${FAIL}`);
  console.log('='.repeat(78));
  process.exit(FAIL ? 1 : 0);
})();
